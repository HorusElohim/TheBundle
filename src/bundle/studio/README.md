# TheBundle Studio

A private, read-only control plane for the GPU host it runs on: live GPU, host and ComfyUI telemetry over a
WebSocket. It never submits jobs, downloads models or calls paid providers.

## Run

Install `thebundle[website-core]` on the GPU host and start the site:

```sh
bundle website site start studio --host 127.0.0.1 --port 8100
```

`/` is the dashboard; `/ws/telemetry` streams a `StudioSnapshot` JSON each time a source changes;
`/api/status` returns one snapshot in which every source has answered, for scripts.

| Variable | Default | Meaning |
|---|---|---|
| `BUNDLE_STUDIO_NODE_NAME` | the hostname | Name shown for this host |
| `BUNDLE_STUDIO_COMFY_PORT` | `8188` | ComfyUI port on this host's loopback |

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
- **Never invented**: a value nobody measured is `null` and renders as `—`; charts break where samples are
  missing; timestamps come from the server. A restarted stream never replays the previous session's values.

## Security

There is no application login: the network is the boundary. The CLI refuses wildcard and public bind addresses.
Bind to loopback, or to a private address that only trusted peers reach (for example through WireGuard, with a
host firewall that admits only them). The WebSocket refuses other origins, so a page on another site cannot read
the stream from a peer's browser. Never publish the port on a router or behind a public reverse proxy.

## Next increments

1. A local ComfyUI installation and a reproducible native workflow benchmark.
2. Typed workflow submission, durable job tracking and private asset delivery.
3. Provider adapters with explicit approval for any paid job.
