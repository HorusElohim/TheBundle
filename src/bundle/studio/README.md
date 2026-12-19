# TheBundle Studio

A private control plane for the GPU host it runs on: live GPU, host and ComfyUI telemetry over a WebSocket, and
the host's ComfyUI under `/comfy/`. Studio itself never submits jobs, downloads models or calls paid providers;
what runs in ComfyUI is the operator's own action there.

## Run

Install `thebundle[studio]` on the GPU host and start the site:

```sh
bundle website site start studio --host 127.0.0.1 --port 8100
```

`/` is the dashboard; `/ws/telemetry` streams a `StudioSnapshot` JSON each time a source changes;
`/api/status` returns one snapshot in which every source has answered, for scripts; `/comfy/` is ComfyUI, linked
from the dashboard while it is online.

| Variable | Default | Meaning |
|---|---|---|
| `BUNDLE_STUDIO_NODE_NAME` | the hostname | Name shown for this host |
| `BUNDLE_STUDIO_COMFY_PORT` | `8188` | ComfyUI port on this host's loopback |
| `BUNDLE_STUDIO_PODS` | none | Comma-separated `bundle.pods` names to show, e.g. `ai/comfyui` |
| `BUNDLE_PODS_ROOT` | the package's pods | Pods folder holding those pods' `.env` and data |

## How it works

- **One set of sources for every viewer** (`bundle.studio.StudioHub`). They start with the first viewer and stop
  with the last one, so an unwatched Studio spawns nothing. Each viewer holds only the latest snapshot: a slow
  client skips stale ones instead of queueing them.
- **GPU**: a single `nvidia-smi --query-gpu=... --loop-ms=1000` process, read line by line through
  `bundle.core.process.ProcessStream` with bounded output. A failed stream restarts with back-off (2 s to 60 s)
  and the outage is logged once.
- **Host**: CPU load from `/proc/stat`, memory from `/proc/meminfo`, storage of the home directory.
- **ComfyUI**: `GET /prompt` on `127.0.0.1` only (bounded, no redirects); the model inventory is read once each
  time ComfyUI comes online. Workflow payloads are never read.
- **Pods**: every 5 s, `bundle.pods.PodManager.state()` (`docker compose ps --all`) for each configured pod, so
  Studio shows the same typed lifecycle as `bundle pods status`: absent, stopped, starting, healthy, unhealthy,
  running or failing, with container status and published ports. Read-only: the site never starts, stops or
  executes anything, and the Docker socket stays on the server. While Docker does not answer, polling backs off
  up to 60 s. The Studio user needs Docker access (the `docker` group).
- **ComfyUI access**: `/comfy/...` and its `/comfy/ws` progress stream are forwarded to the same loopback port, so
  the pod keeps publishing on `127.0.0.1` and Studio stays the only address peers reach. Requests stream both ways
  without buffering; the browser's `Host`, `Origin`, `Referer` and cookies are not forwarded.
- **Never invented**: a value nobody measured is `null` and renders as `—`; charts break where samples are
  missing; timestamps come from the server. A restarted stream never replays the previous session's values.

## Security

There is no application login: the network is the boundary. The CLI refuses wildcard and public bind addresses.
Bind to loopback, or to a private address that only trusted peers reach (for example through WireGuard, with a
host firewall that admits only them). Every peer that reaches Studio can run ComfyUI workflows, upload inputs and
read outputs through `/comfy/`. Telemetry, ComfyUI requests and both WebSockets refuse other origins
(`Origin` or `Sec-Fetch-Site: cross-site`), so a page on another site cannot read the streams or queue a workflow
from a peer's browser. ComfyUI's own guard covers loopback hosts only, so this check is what protects it behind
Studio. `/comfy/` alone allows the inline and evaluated scripts the ComfyUI frontend needs. Never publish the port on a router or behind a public reverse proxy.

## Next increments

1. Typed workflow submission, durable job tracking and private asset delivery.
2. Provider adapters with explicit approval for any paid job.
