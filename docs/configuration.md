# Configuration

The code ships neutral defaults. Everything specific to a deployment (host
names, addresses, credentials, time zone, trusted namespaces) comes from one
of four places, none of them in this repository:

1. **Server environment**: env vars set by the deployment (Helm values).
2. **Board `settings.toml`**: on each board's CIRCUITPY volume, gitignored;
   `boards/matrixportal-s3/settings.toml.example` documents the keys.
3. **GitHub Actions repository secrets**: for CI. Use secrets, not plain
   variables: public run logs print variables unmasked.
4. **Local environment** on the Mac running the bridge and scripts.

"Production" below means the value the owner's deployment uses; it is set
privately and never committed.

## Server (led-visualsgen) environment

| Name | Meaning | Default | Production |
|------|---------|---------|------------|
| `HOST` | Bind address | `0.0.0.0` | (set privately) |
| `PORT` | HTTP port | `8080` | (set privately) |
| `DATA_DIR` | State directory (bakes, catalog, presets, scenes, schedules) | `./data` (`/data` in the image) | (set privately) |
| `FIRMWARE_DIR` | Board firmware served at `GET /firmware/<panel>/code.py` | the repo's `boards/` | (set privately) |
| `STREAM_HOST_<ID>` | Address of a board's TCP frame port (e.g. `STREAM_HOST_S3`); unset = that panel has no streamed shows | unset | (set privately) |
| `WEB_PASSWORD_<ID>` | A board's CircuitPython web-workflow password, for pushing files to it | unset (pushes answer 503) | (set privately) |
| `OWNER_PASSWORD_FILE` | File holding the web UI's owner password, read on every sign-in | `/tmp/ledwall-admin` | (set privately) |
| `LEDWALL_CALLER_NAMES` | JSON `{"<namespace>": "<name>"}`: in-cluster namespaces trusted as the owner, named by reverse DNS of the caller | empty: no namespace is trusted | (set privately) |
| `SESSION_LINKS` | JSON `{"<namespace>": "https://…/{session}"}`: where a declared agent session can be viewed | empty: no links | (set privately) |
| `TZ` | IANA zone for schedules when the site (`PUT /site`) sets none | `UTC` | (set privately) |
| `LEDWALL_TZ` | IANA zone the `live/clock.py` script shows (its `TZ_OFFSET_H` knob adds hours on top) | `UTC` | (set privately) |

## Agent-side tools (`catalog/ledp`)

| Name | Meaning | Default | Production |
|------|---------|---------|------------|
| `VISUALS_API` | Base URL of the server | `http://localhost:8080` | (set privately) |
| `LEDWALL_TZ` | IANA zone used to date new catalog entries | `UTC` | (set privately) |

## Board `settings.toml`

| Key | Meaning | Default | Production |
|-----|---------|---------|------------|
| `CIRCUITPY_WIFI_SSID`, `CIRCUITPY_WIFI_PASSWORD` | Primary Wi-Fi network | none: Wi-Fi off | (set privately) |
| `CIRCUITPY_WEB_API_PASSWORD` | Web-workflow password (S3) | none: web workflow off | (set privately) |
| `MATRIX_LED_SERVER` | Server base URL for server mode, e.g. `http://192.0.2.159:8080`; pin it, never a floating address | unset: local playlist only | (set privately) |
| `WIFI_<n>_SSID`, `WIFI_<n>_PASSWORD`, `WIFI_<n>_SERVER` | Fallback networks (S3, n from 2, contiguous), each with its own server URL or none | unset | (set privately) |
| `CF_ACCESS_CLIENT_ID`, `CF_ACCESS_CLIENT_SECRET` | Cloudflare Access service token, sent only to an `https://` server | unset | (set privately) |
| `MATRIX_STREAM_PORT` | S3 TCP frame port; `0` disables it | `5001` | (set privately) |
| `MATRIX_CTL_PORT` | S3 control port | `5002` | (set privately) |
| `MATRIX_LED_POLL_ON_USB` | Diagnostics: keep server mode running while USB is attached | unset | unset |
| `CIRCUITPY_PYSTACK_SIZE` | M4 interpreter stack (see device maintenance) | firmware default | (set privately) |

## GitHub Actions secrets

| Secret | Meaning | Used by | Production |
|--------|---------|---------|------------|
| `LEDWALL_PUSH_REGISTRY` | Registry `host[:port]` the release runners push to, over plain HTTP | `release.yml` | (set privately) |

`release.yml` runs only in the canonical repository on the self-hosted
`ledwall-ci` and `ledwall-build` runners and fails early if this secret is
missing. Pull requests run on GitHub-hosted runners and need no secrets.
Also enable *Settings → Actions → General → Require approval for all
external contributors*.

## Local tools (Mac)

| Name | Meaning | Default |
|------|---------|---------|
| `S3_HOST` | S3 board address for `deploy.sh`, `s3-console.py`, the examples | `matrixportal-s3.local` in the examples; required elsewhere |
| `S3_WEB_PASSWORD` | The S3's `CIRCUITPY_WEB_API_PASSWORD` | required by `deploy.sh` / `s3-console.py` |
| `MATRIXS3BOOT` | Mount point of the S3 bootloader volume | `/Volumes/MATRXS3BOOT` |
| `TWOZERO_URL`, `TWOZERO_AGENT_CFG` | TouchDesigner MCP hub and agent config for `integrations/td/twozero_preflight.sh` | `http://localhost:40404/`, `~/.claude.json` |

The Chromatik projects (`integrations/chromatik/*.lxp`) load two images from
`/Users/Shared/ledwall/` (`eyes-blue.jpeg`, `agent-avatar.png`); put your own
images there or relink them in Chromatik.
