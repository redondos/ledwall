# led-visualsgen: build, deployment, network

## Release

Nothing builds on a push. Test on this Mac until the change does what it
should, merge it, then **tag**: the tag is what builds and publishes the
image. A published version is never rebuilt, so `led-visualsgen:X.Y.Z` names
one set of bytes.

### 1. Test locally

From the repo root:

```sh
uv run pytest                                  # the suite CI runs, ~30 s
uv run pyflakes ledwall visualsgen fx live catalog tests scripts boards examples
uv run visualsgen/server.py --port 8080 --data-dir ./data   # http://localhost:8080
```

The local server bakes, previews and serves the UI like the pod; a board only
talks to it if its `MATRIX_LED_SERVER` points here. To try the image itself
(a qemu cross-build on Apple Silicon; the node is amd64):

```sh
podman build --platform linux/amd64 -f visualsgen/Dockerfile -t led-visualsgen:dev .
podman run --rm -p 8080:8080 led-visualsgen:dev
```

Every PR runs the same `pytest` and `pyflakes` (`.github/workflows/test.yml`)
on GitHub-hosted runners; pushes to `main` rerun it on the self-hosted
`ledwall-ci` pool. Merge when it is green.

### 2. Cut the release

1. Bump `__version__` in `ledwall/__init__.py`. That is the version the
   server reports (`Server: led-visualsgen/X.Y.Z`). Do it in the PR that
   ships, or in a one-line PR, and merge.
2. Tag the merge commit and push the tag:

   ```sh
   git fetch origin
   git tag -a v0.22.1 origin/main -m "led-visualsgen 0.22.1: <what changed>"
   git push origin v0.22.1
   gh run watch "$(gh run list -w release -L1 --json databaseId -q '.[0].databaseId')"
   ```

3. `release.yml` then, in order:
   - refuses a tag that is not `v` + `__version__`;
   - refuses a version already in the registry;
   - reruns the tests on the tagged commit;
   - builds the image natively on the `ledwall-build` runners (buildah);
   - pushes `led-visualsgen:0.22.1` to the registry in the repository secret
     `LEDWALL_PUSH_REGISTRY` and writes the digest to the run summary.
4. Deploy: bump `version` and `appVersion` in
   [`deploy/helm/led-visualsgen/Chart.yaml`](../deploy/helm/led-visualsgen/Chart.yaml)
   in the same PR as `__version__`, or set `image.tag` in your own values.

A release that fails **before** the push published nothing: fix it on `main`,
then move the tag (`git push origin :refs/tags/v0.22.1`, re-tag the new
commit, push). Once the image is in the registry the version is spent; bump
to the next one.

### Registry addresses

The runners push to the registry named by the repository **secret**
`LEDWALL_PUSH_REGISTRY` (host[:port], e.g. `registry.example.internal:5000`)
over plain HTTP; the workflow masks it in logs. See
[configuration](configuration.md). Workloads always *pull* by `registry.example.home`: both names front
the same storage, and containerd on the node cannot resolve cluster DNS (see
the gitops repo's `docs/infrastructure/docker-registry.md`).

### If the cluster's CI is down

Build and push the same version from a Mac. `registry.example.home` is the
LAN ingress (192.0.2.154) with the `*.example.com` certificate, so TLS
verification has to be off:

```sh
podman build --platform linux/amd64 -f visualsgen/Dockerfile \
  -t registry.example.home/led-visualsgen:0.22.1 .
podman push --tls-verify=false registry.example.home/led-visualsgen:0.22.1
```

Still tag the commit afterwards, so the version maps to a commit. The release
workflow will then refuse to rebuild it, which is the point.

## CI and runner security

`.github/workflows/test.yml` runs pyflakes and pytest on every pull request
and every push to `main`; `release.yml` builds and pushes the server image on
a `vX.Y.Z` tag.

Pull requests, including those from forks, run only on
GitHub-hosted `ubuntu-latest` runners and never on the self-hosted runners;
the workflows never use `pull_request_target`. Self-hosted runners serve only
owner-only events (pushes to `main`, release tags) in this repository.
Maintainers: enable *Settings → Actions → General → Require approval for all
external contributors*, and keep registry addresses in repository **secrets**,
never in plain variables, which public run logs print unmasked.

## Deployment

The Helm chart is [`deploy/helm/led-visualsgen/`](../deploy/helm/led-visualsgen/)
(Deployment, Service, PVC, optional Ingress); its README covers install and
the settings that matter. The reference deployment adds, in its own values:

- LAN: **`192.0.2.159:8080`**, a MetalLB VIP pinned with
  `service.loadBalancerIPs`. This is the boards' `MATRIX_LED_SERVER`, so it
  must never float.
- In-cluster: `http://led-visualsgen.<namespace>.svc.cluster.local:8080`,
  which is what an agent or Home Assistant in the cluster calls.
- Storage: the chart's claim `led-visualsgen-data` (100 Mi) at `/data`.
- A network policy admitting TCP 8080 from the agent's namespace and from
  the LAN, with egress to DNS only (plus the boards, for streaming).

Deploy only versions the release workflow published ([Release](#release)).

## Network topology — three subnets, one of them NATed

Three address ranges, and knowing which is which saves an hour of
misdiagnosis (it cost one on 2026-10-25):

| Range | What lives there |
|---|---|
| `198.51.100.0/24` | the Nest mesh: **both panels** and the Mac. The S3 is `198.51.100.195` |
| `192.0.2.0/24` | the upstream LAN the cluster is on. The MetalLB VIP `192.0.2.159` and the ingress `192.0.2.154` |
| `203.0.113.3` | the node's own interface. Not reachable from either LAN; `kubectl` only |

**The Nest router NATs 86 → 1, so everything on the WiFi side reaches the
server as a single source address, `192.0.2.8`** (the router's WAN
address). That is the whole reason the Calico ingress rule is written as LAN
`192.0.2.0/24`: a per-device allowlist of `198.51.100.x` would match
nothing, and **the server cannot tell the panels apart by source IP** — in
`[http]` logs an M4 fetch and a laptop curl look identical. Both appear as:

```
[http] 192.0.2.8 "GET /p/64x32/stream HTTP/1.1" 200 -
```

Use the request path (`/p/64x32/` is the M4, `/p/64x64/` the S3) or
`X-Flash-Free` to attribute traffic, never the address. Requests arriving via
the ingress instead show the ingress controller's **pod** IP (`10.1.x.x`), so
"human through the hostname" and "board through the VIP" are at least
distinguishable.

The direction that matters for each board is different, which is why one
asymmetry is invisible until something breaks:

- **Board → server** works from 86 through the NAT. This is the M4's only
  channel, and why its `MATRIX_LED_SERVER` has always been correct.
- **Server → board** works too (the pod connects to `198.51.100.195:5001/5002`
  directly, and cluster DNS resolves the board's `.lan` name). This is the
  S3's frame path, `STREAM_HOST_S3`.

**Testing from the Mac needs one precaution.** This laptop also runs a VPN
whose `utun11` claims `192.0.2.0/24` and black-holes it, so a plain
`curl http://192.0.2.159:8080/` times out while the boards are fine. Bind to
the LAN interface to test the path a board actually takes:

```sh
curl --interface 198.51.100.40 http://192.0.2.159:8080/healthz   # 200
curl http://192.0.2.159:8080/healthz                             # times out via utun11
```

A tagged probe is how the NAT was confirmed, and is the fastest way to re-check
it after any router change — the URL comes back in the server log under
whatever source address the server actually sees:

```sh
curl -s --interface 198.51.100.40 "http://192.0.2.159:8080/healthz?probe=mac" >/dev/null
kubectl -n visuals logs deploy/led-visualsgen --since=60s | grep probe=mac
```
