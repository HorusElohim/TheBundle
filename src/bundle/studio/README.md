# TheBundle Studio

A private control plane for the GPU host it runs on: live GPU, host and ComfyUI telemetry over a WebSocket, a
library of ComfyUI workflows to run, paid Higgsfield generations inside an owner-set budget, durable generation jobs
with their results, and the host's ComfyUI under `/comfy/`. Studio never resubmits a job on its own, never downloads
models, and never spends money without the owner's approval of that one job.

## Run

Install `thebundle[studio]` on the GPU host and start the site:

```sh
bundle website site start studio --host 127.0.0.1 --port 8100
```

Every page is reached from Studio's navigation bar: **Dashboard** (`/`: telemetry and the recent jobs),
**Workflows** (`/workflows`: choose the provider, ComfyUI's library with upload and a run page per workflow, or the
curated Higgsfield models with a run page each), **Jobs** (`/jobs`: every job, live, filterable by state; each opens its
detail page with the result player, and the approval of a paid job), **Budget** (`/budget`: the paid-generation switch,
the caps, spend and the ledger) and **ComfyUI** (`/comfy/`).
`/ws/telemetry` streams a `StudioSnapshot` JSON each time a source changes; `/api/status` returns one snapshot in
which every source has answered, for scripts.

| Variable | Default | Meaning |
|---|---|---|
| `BUNDLE_STUDIO_NODE_NAME` | the hostname | Name shown for this host |
| `BUNDLE_STUDIO_COMFY_PORT` | `8188` | ComfyUI port on this host's loopback |
| `BUNDLE_STUDIO_PODS` | none | Comma-separated `bundle.pods` names to show, e.g. `ai/comfyui` |
| `BUNDLE_PODS_ROOT` | the package's pods | Pods folder holding those pods' `.env` and data |
| `BUNDLE_STUDIO_DATA` | `~/.local/share/thebundle-studio` | Job store (`jobs.sqlite3`) and workflow library (`workflows/`) |
| `BUNDLE_STUDIO_COMFY_OUTPUT` | none | ComfyUI's output folder on this host (the pod's `data/output`); job results are served from it, and Higgsfield outputs are downloaded into its `higgsfield/` folder |
| `HF_API_KEY_ID`, `HF_API_KEY_SECRET` | none | The Higgsfield API key; without both, Higgsfield is "not configured" and its models are disabled |

## Workflow library

`<data>/workflows/` holds one workflow per name: `<name>.api.json` is what runs, and `<name>.json`, when present,
is the ComfyUI editor graph it was exported from. ComfyUI's server executes only the API format, so an upload of an
editor-only file is refused with the way out: in ComfyUI, *Workflow → Export (API)*. The editor graph is optional;
with it, a job keeps a graph that shows the values it ran with, and **Open in ComfyUI** loads it. The library is
seeded once with the ComfyUI pod's benchmark templates (`bench/workflows/*.api.json`); later changes are the owner's.

For each workflow Studio detects the inputs worth a form field: prompt texts, seeds, widths, heights, frame counts
and lengths, and the output filename prefix, with the workflow's values as defaults. A seed of `-1` draws a random
seed; the seed actually submitted is recorded with the job. The run page also shows the API JSON to edit, run
as written, or save under a new name.

## Jobs

One typed lifecycle, owned by `bundle.studio.service.JobService` and stored in SQLite:
`[awaiting_approval →] queued → submitted → running → succeeded | failed | interrupted | cancelled`. Only a paid job
starts awaiting approval (see [Paid generation](#paid-generation-higgsfield)). A ComfyUI job records its workflow, the
provider (`comfyui`) and its `prompt_id`, the API prompt submitted, the editor graph sent along as
`extra_data.extra_pnginfo.workflow`, the requested parameters and the seeds used, ComfyUI's own start and end
times, ComfyUI's error text, and its outputs.

- **Progress** comes from ComfyUI's WebSocket (Studio's own client id) and is never estimated; the end state comes
  from ComfyUI's history.
- **Reconciliation**: when Studio starts, and each time it reconnects to ComfyUI, every unfinished job is checked
  against ComfyUI's queue and `/history/{prompt_id}`. A job ComfyUI finished takes ComfyUI's state; a job ComfyUI no
  longer knows (it restarted) becomes `interrupted`; a job Studio never handed over becomes `interrupted` too.
  Nothing is resubmitted: **Re-run** is an explicit action, and draws new seeds only where `-1` was asked.
- **Outputs are never copied**: a succeeded job references each file where ComfyUI wrote it under the output
  folder (relative path, size, SHA-256, media type) and Studio serves it from there. Paths resolve strictly inside
  the output folder, symbolic links included.

| Route | Answer |
|---|---|
| `GET /api/workflows`, `GET /api/workflows/{name}` | The library; one workflow with its API prompt and detected inputs |
| `PUT /api/workflows/{name}` | Store `{"api": ..., "graph": ...}`; `422` with the export hint for an editor-only file |
| `POST /api/jobs` | Run `{"workflow": name, "values": {"<node>/<input>": value}}`, or an edited `"prompt"`; `201` with the job. `{"provider": "higgsfield", "model": slug, "values": {...}}` creates a paid job awaiting approval at Higgsfield's estimate (`503` not configured, `422` refused inputs) |
| `GET /api/jobs?state=...` | Newest first, optionally by state |
| `GET /api/jobs/{id}` | The job, with the submitted prompt |
| `POST /api/jobs/{id}/cancel` | Drops a queued job from ComfyUI's queue; interrupts a running one, which ends `cancelled`. A paid job is cancelled before approval or while Higgsfield has it queued; once Higgsfield started it, `409` |
| `POST /api/jobs/{id}/estimate` | Asks Higgsfield again for the price of a job awaiting approval |
| `POST /api/jobs/{id}/approve` | `{"usd": "<the estimate shown>"}`: reserves it and sends the job; `403` outside the budget, `409` when the estimate changed |
| `POST /api/jobs/{id}/rerun` | A new job with the same request |
| `POST /api/jobs/{id}/open-in-comfy` | Stores the job's graph in ComfyUI's `workflows/studio-open/` and returns the link that opens it |
| `GET /api/jobs/{id}/assets/{n}` | Output `n` (range requests for seeking; `?download=1` to save): `404` unknown job or output, `409` job not succeeded, `410` file gone |
| `WS /ws/jobs` | Every job change, as the job view above |
| `GET /api/models` | The curated Higgsfield models with their inputs, and whether Higgsfield is configured |
| `GET /api/budget`, `PUT /api/budget` | The switch and caps (`PUT` sets them), committed spend today and this month, what is left, and the ledger |

```sh
curl -s -X POST http://192.168.1.20:8100/api/jobs -H 'Content-Type: application/json' \
  -d '{"workflow": "video_ltx2_3_t2v", "values": {"267:266/value": "a red fox at dawn", "267:237/noise_seed": -1}}'
```

## Paid generation (Higgsfield)

Studio runs [Higgsfield API](https://docs.higgsfield.ai) models as ordinary jobs next to ComfyUI, from this host only.

**Setup.** Create an API key in the Higgsfield Console (the API is billed separately from the website's plans) and
put it in an env file only the Studio user can read, outside the repository:

```sh
install -d -m 700 ~/.config/thebundle-studio
install -m 600 /dev/null ~/.config/thebundle-studio/higgsfield.env
$EDITOR ~/.config/thebundle-studio/higgsfield.env   # HF_API_KEY_ID=...  HF_API_KEY_SECRET=...
```

The user unit loads it with `EnvironmentFile=-%h/.config/thebundle-studio/higgsfield.env`: a missing file means
"Higgsfield not configured", and the Higgsfield models are disabled. The key is held by the provider's HTTP client
only: it is never logged, never rendered, never in an API answer, and never sent to the hosts outputs download from.

**Models.** The curated list is in `higgsfield.py` (`CURATED`): each model's endpoint and the inputs Studio offers,
taken from its API reference, with slugs from `GET /models`. Images: Soul 2 (`higgsfield-ai/soul/v2/standard`) and
Kling Image 4.0 (`kling-image/v4.0/text-to-image`). Video, Wan only: Wan 3.0 (`alibaba/wan-3.0/text-to-video`) and
Wan 3.0 Prime (`alibaba/wan-3.0-prime/text-to-video`), defaulting to 720p. Changing it is a code change the owner
reviews. Higgsfield's `/estimate` gives Wan no number, only its published rates per video second; Studio prices a
Wan job as the rate at its resolution times its duration. That is the list price before any account discount, so
the ledger may hold slightly more than Higgsfield charges, never less. An answer in any other form has no price,
and the job is refused.

**Budget.** Persisted in the job store: a switch for paid generation, **off** until the owner turns it on, and caps
in USD per job, per day and per month (defaults $2, $10, $50), all set on the Budget page. Higgsfield has no balance
endpoint, no spend limit and no cost on a finished request, so Studio keeps its own ledger of the estimates it
approved: a job's estimate is **reserved** at approval, **settled** when Higgsfield completes it, and **released**
when it fails, is moderated, is cancelled or is interrupted (Higgsfield does not charge those). Committed spend is
reserved plus settled; days and months are the host's local time. A cap admits a job that reaches it exactly.

**Approval.** A paid job is created `awaiting_approval` at Higgsfield's estimate for its exact request (estimates are
free). Its page shows the estimate, what each cap still allows, and why approval would be refused right now. Nothing
leaves the host until the owner clicks **Approve and spend $X**: Studio then checks the switch and every cap, writes
the reservation and the queued job in one transaction, and only then sends the request. An estimate older than five
minutes is asked again first; if the price changed, the approval is refused so the owner sees the new one.
`POST /api/jobs` cannot approve anything.

**Following a job.** The submit carries the Studio job id as its `Idempotency-Key`, so a repeat of the same request
returns the original request instead of starting (or charging) another. Studio polls the request's status: first
after 2 s, then ×1.5 with jitter up to 10 s. `in_progress` becomes `running`; `completed` downloads every output into
`<output root>/higgsfield/<job id>/` and the job succeeds (Higgsfield keeps outputs for seven days and there is no
local source, so this is the first local copy, not a duplicate); `failed` and `nsfw` become `failed` (the latter with
a "Moderated" reason); `canceled` becomes `cancelled`. Cancel works while Higgsfield still has the request queued;
after that it answers `409`.

**Restarts.** An approved job is followed by its request id; it is never submitted again. If Studio stopped before
Higgsfield answered the submit, the same request goes again under the same idempotency key, which returns the original
request (or starts the one the owner approved, if the first never arrived). A request Higgsfield no longer knows
(deleted or expired) ends the job `interrupted` and releases its reservation. A job awaiting approval keeps waiting.

**No webhooks.** Higgsfield can call back a public HTTPS URL when a request ends. Studio's boundary is the private
network (loopback, LAN or WireGuard): accepting callbacks would mean publishing an endpoint on the internet, so Studio
polls instead and keeps every connection outbound.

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
host firewall that admits only them). Every peer that reaches Studio, on the LAN or through WireGuard, can submit
and cancel jobs, add workflows to the library, read every job and its outputs, and use ComfyUI through `/comfy/`;
scripts use the same job API without a login. The same peers can change the budget and approve paid jobs: anyone who reaches Studio can spend up to the caps.
Telemetry, the workflow and job APIs, ComfyUI requests and every
WebSocket refuse other origins (`Origin` or `Sec-Fetch-Site: cross-site`), so a page on another site cannot read
them or queue a workflow from a peer's browser; request bodies are capped at 32 MiB. ComfyUI's own guard covers loopback hosts only, so this check is what protects it behind
Studio. `/comfy/` alone allows the inline and evaluated scripts the ComfyUI frontend needs. Never publish the port on a router or behind a public reverse proxy.

## Next increments

1. A storyboard editor that submits its shots as jobs.
