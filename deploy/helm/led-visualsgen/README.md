# led-visualsgen Helm chart

Runs the ledwall server (`visualsgen/`) on Kubernetes: one pod, one small
volume, a Service the boards talk to and an optional Ingress for people.

## Install

There is no public image, so build one and push it where your cluster can
pull from (the release workflow does this on a `vX.Y.Z` tag):

```sh
podman build --platform linux/amd64 -f visualsgen/Dockerfile \
  -t registry.example/led-visualsgen:0.34.3 .
podman push registry.example/led-visualsgen:0.34.3
```

Then, with a values file of your own:

```yaml
# my-values.yaml
image:
  repository: registry.example/led-visualsgen
service:
  type: LoadBalancer
  loadBalancerIPs: "192.0.2.50"   # the address the boards' settings.toml points at
env:
  - name: LEDWALL_TZ
    value: America/New_York
  - name: STREAM_HOST_S3           # the S3's address, for live streaming
    value: "192.0.2.10"
```

```sh
helm install ledwall deploy/helm/led-visualsgen -n ledwall --create-namespace -f my-values.yaml
```

Every setting is documented in [`values.yaml`](values.yaml); the server's own
environment variables are in [docs/configuration.md](../../../docs/configuration.md).

## What to get right

- **The boards need a fixed address.** They cannot resolve cluster DNS and
  their server URL lives in each board's `settings.toml`, so expose the
  Service on an IP that never changes (a LoadBalancer with a pinned address,
  for example MetalLB via `service.loadBalancerIPs`).
- **The Ingress is for people only.** Put SSO in front of it if you like; the
  boards never use it.
- **Live streaming needs a route to the S3** on TCP 5001. If the boards sit
  behind NAT on another network, give the pod a leg onto it (a Multus
  attachment in `podAnnotations`) and set `STREAM_HOST_S3`.
- **The volume is the only copy of what you make**: catalog entries, presets,
  scenes, schedules. The claim is kept on `helm uninstall`
  (`helm.sh/resource-policy: keep`); back it up anyway.
- **Owner access** comes from a password Secret (`ownerPassword`), from
  loopback (`kubectl port-forward`), or from the namespaces you list in
  `LEDWALL_CALLER_NAMES`, which is how an agent or Home Assistant running in
  the cluster gets owner rights.

Resource names are fixed (`led-visualsgen`, claim `led-visualsgen-data`), so
install one release per namespace.
