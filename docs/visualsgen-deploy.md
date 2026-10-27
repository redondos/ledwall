# led-visualsgen: build, deployment, network

## Build and push

The image is `linux/amd64` — the cluster node (node1) is amd64, so an
Apple Silicon Mac cross-builds it under qemu (podman handles this
transparently; an arm64 build CrashLoops on `exec format error` — 0.1.0 did).
Build from **this** directory,
not from `visualsgen/`: the image needs the `ledwall/` package too.

```sh
cd ledwall
docker build --platform linux/amd64 -f visualsgen/Dockerfile \
  -t registry.example.home/led-visualsgen:0.4.0 .
docker push registry.example.home/led-visualsgen:0.4.0
```

`registry.example.home` resolves to the LAN ingress LoadBalancer
(192.0.2.154) and serves HTTPS with the `*.homelab.com` cert, so the
hostname never matches and the push fails until the daemon is told to trust
it. Per homelab `docs/infrastructure/docker-registry.md`, add to
`/etc/docker/daemon.json` and restart Docker:

```json
{ "insecure-registries": ["registry.example.home"] }
```

With podman the same doc's flow is a flag instead of a config file:

```sh
podman build --platform linux/amd64 -f visualsgen/Dockerfile \
  -t registry.example.home/led-visualsgen:0.4.0 .
podman push --tls-verify=false registry.example.home/led-visualsgen:0.4.0
```

That LAN path is for pushing from a Mac. Builds that run *inside* the cluster
push to `docker-registry.tools.svc.cluster.local:5000` over plain HTTP
(Kaniko) instead; both names front the same storage, and workloads always
*pull* by the `registry.example.home` name because containerd on the node
cannot resolve cluster DNS.

## Deployment

Manifests live in the homelab gitops repo at
`argocd/visuals/led-visualsgen/`:

| File | What it is |
|---|---|
| `app.yaml` | Picked up by the `apps-from-local-charts` ApplicationSet (namespace `visuals`, `CreateNamespace=true`). |
| `led-visualsgen-chart/` | Deployment, Service, PVC. |
| `values/microk8s.yaml` | Image tag and the pinned LoadBalancer IP. |
| `resources/global-network-policy.yaml` | Calico: ingress TCP 8080 from the `hermes` namespace and from LAN `192.0.2.0/24`, egress to kube-dns only. |

- LAN: **`192.0.2.159:8080`**, a MetalLB VIP pinned with
  `metallb.universe.tf/loadBalancerIPs`. This is the board's
  `MATRIX_LED_SERVER`, so it must never float.
- In-cluster: `http://led-visualsgen.visuals.svc.cluster.local:8080`, which is
  what hermes calls.
- Storage: PVC `led-visualsgen-data` (`nfs`, 100 Mi) at `/data`.

Bump the tag in `values/microk8s.yaml` and the chart's `values.yaml` together
after a rebuild.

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
