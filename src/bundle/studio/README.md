# TheBundle Studio

A private control plane for the GPU host it runs on: live GPU, host and ComfyUI telemetry over a WebSocket, a
library of ComfyUI workflows to run, a reviewed catalog of the models they load with verified installs, paid
Higgsfield generations inside an owner-set budget, durable generation jobs with their results, and the host's ComfyUI
under `/comfy/`. Studio never resubmits a job on its own, installs only catalogued `.safetensors` files whose SHA-256
matches, never deletes a model, and never spends money without the owner's approval of that one job.

## Run

Install `thebundle[studio]` on the GPU host and start the site:

```sh
bundle website site start studio --host 127.0.0.1 --port 8100
```

Every page is reached from Studio's navigation: **Home** (`/`: where to start, the jobs under way, the latest results
and this host's telemetry), **Portalis** (`/portalis`: receive files from other devices and share this Studio's, see
[Portalis](#portalis)), **Montage** (`/montage`: make a montage from a Portalis share link; each link is a project
whose page goes step by step, Files, Scenes, Best moments, Edit, Video), **Storyboards** (`/storyboards`),
**Workflows** (`/workflows`: ComfyUI's library with a run page per workflow, or the curated paid Higgsfield models),
**Music** (`/audio`: the DJ library and its decks, see [Audio](#audio)), **Devices** (`/devices`),
**Jobs** (`/jobs`: every job by day, live, by state and type, with a project's file analyses folded into one entry; each
opens its page with the result, and the approval of a paid job), **Models** (`/models`: the catalog with each model's
state, license and workflows, **Install**, and the files on disk the catalog does not know), **Budget** (`/budget`: the
paid-generation switch, the caps, spend and the ledger) and **ComfyUI** (`/comfy/`). What only some readers need
(measurements, provenance, raw JSON) is on the same page in closed details. The pages' shared code is `static/ui.js`;
the typeface, Instrument Sans, is served from `static/` under the SIL Open Font License.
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
| `BUNDLE_STUDIO_MODELS` | none | ComfyUI's models folder on this host (the pod's `data/models`); without it Studio shows the catalog but cannot check or install models, and runs workflows unchecked |
| `HF_TOKEN`, `CIVITAI_TOKEN` | none | Optional download tokens for gated or rate-limited files; each is sent only to its own host (`huggingface.co`, `civitai.com`) |
| `BUNDLE_STUDIO_PORTALIS` | `<data>/portalis` once Portalis is installed | The Portalis receiver's private folder (created mode `0700`). Portalis and Montage are off until `bundle install portalis` (see [Portalis](#portalis)) |
| `BUNDLE_STUDIO_PORTALIS_OUTPUT` | the private folder's `output/` | Where received files are saved; only this user may write there. Choose it before the first download: a collection keeps the folder it started in, and Studio offers only files in the current one |
| `BUNDLE_STUDIO_PORTALIS_SHARE` | off | `1` lets this host share too: it then listens on its local network (ports 6881-6999, TCP and UDP) |
| `BUNDLE_STUDIO_REKORDBOX` | `~/Library/Pioneer/rekordbox` | rekordbox's library folder, read and never written |
| `BUNDLE_STUDIO_MUSIC` | `~/Music/TheBundle Studio` | Where the audio section writes edits and the rekordbox XML |

## Workflow library

`<data>/workflows/` holds one workflow per name: `<name>.api.json` is what runs, and `<name>.json`, when present,
is the ComfyUI editor graph it was exported from. ComfyUI's server executes only the API format, so an upload of an
editor-only file is refused with the way out: in ComfyUI, *Workflow → Export (API)*. The editor graph is optional;
with it, a job keeps a graph that shows the values it ran with, and **Open in ComfyUI** loads it. The library is
seeded once with the ComfyUI pod's workflow templates (`bench/workflows/*.api.json`: the LTX-2.3 and Wan 2.2
benchmark templates, and the owner's Qwen-Image-2.1 + SeedVR2 2x upscale); later changes are the owner's.

For each workflow Studio detects the inputs worth a form field: prompt texts, seeds, widths, heights, frame counts
and lengths, and the output filename prefix, with the workflow's values as defaults. A seed of `-1` draws a random
seed; the seed actually submitted is recorded with the job. A prompt-enhancer switch (Qwen-Image's) is one prompt
field written to both its arms, and a `ResolutionSelector` offers its aspect ratio and megapixels; a text that only
feeds `system_prompt` inputs and a mask's size are internal, not fields. The run page also shows the API JSON to
edit, run as written, or save under a new name.

## Models

**The catalog** (`catalog.json` beside `catalog.py`) is the one declaration of what Studio may install. It is reviewed
like code and versioned (`"version": 1`). Each entry:

```json
{
  "id": "seedvr2-7b-int8",
  "name": "SeedVR2 7B int8",
  "purpose": "One-step image and video upscaling and restoration, with its VAE.",
  "files": [
    {"folder": "diffusion_models", "name": "seedvr2_7b_int8_convrot.safetensors",
     "url": "https://huggingface.co/Comfy-Org/SeedVR2/resolve/main/diffusion_models/seedvr2_7b_int8_convrot.safetensors",
     "sha256": "5aa0d25f…", "size": 8334897976}
  ],
  "license": {"name": "Apache License 2.0", "url": "https://www.apache.org/licenses/LICENSE-2.0", "commercial": true,
              "excluded_regions": [], "notes": null},
  "source": {"kind": "huggingface", "page": "https://huggingface.co/Comfy-Org/SeedVR2"}
}
```

`folder` is the ComfyUI models folder the file is loaded from, `name` its file name there. Only `.safetensors` is
installable: a pickle checkpoint (`.ckpt`, `.pt`, `.bin`) can run code when it loads, so a catalog naming one is
refused at load and Studio does not start. Ids and `folder/name` paths are unique; hashes are lowercase hex.

**Adding a model.** Take the hash and size from the source, never from a download you have not checked: on Hugging Face,
`GET https://huggingface.co/api/models/<repo>/tree/main/<dir>` lists each file's `lfs.oid` (its SHA-256) and
`lfs.size`; on Civitai, `GET https://civitai.com/api/v1/model-versions/<id>` lists `files[].hashes.SHA256` (uppercase:
lowercase it) and the download URL. Record the license from the model card: its name and URL, whether it allows commercial use, any excluded
regions, and conditions in `notes`. Add the entry, run the Studio tests (they load the shipped catalog), and review it
like any other change.

**Licenses** are recorded and flagged, not enforced: a non-commercial license (for example the Qwen Research License of
Qwen-Image-2.1, research and evaluation only) shows a **Non-commercial** flag on the model and on every workflow that
loads it, with the license's notes and excluded regions. What a license allows the owner is the owner's decision.

**Inventory** (`inventory.py`) is the one reader of the models folder. A scan only stats files: a catalogued file is
`verified` once its SHA-256 matched, `unverified` while its size matches but it was not hashed yet, `mismatch` when
its size or hash differ, `missing` when absent; any other model file (by ComfyUI's model extensions) is `unknown` and
listed under *Not in the catalog*. Hashes are kept in `<data>/model-hashes.json` by path, size and mtime, so a file
is hashed once: when Studio starts it verifies the unverified files in the background, and **Check unchecked files**
on the Models page does it again after the owner copies files in. A page load never hashes.

**Installs are jobs** with provider `download`, on the same lifecycle and store as every other job, one download at a
time (the others wait `queued`). An install first refuses an entry whose file name is already held by a different
file (Studio never replaces or deletes a model) or that the disk cannot take with 1 GiB to spare; then it fetches each
missing file into `<file>.part`, resuming with an HTTP `Range` request after a dropped connection (it gives up after
five failures in a row without a new byte), checks the SHA-256 and only then renames the file into place. A mismatch
fails the job and deletes the `.part`. Progress (bytes and rate) streams on the job's page. **Cancel** stops the
download and keeps the `.part`, so installing again resumes it; a Studio restart resumes an unfinished install where
it stopped.

**Workflow requirements.** The model files a workflow loads are the model-file inputs of its API prompt, with the
folder its editor graph declares in `properties.models` when it does. The workflow page lists each one as installed,
missing (with **Install missing models** for catalogued ones) or not in the catalog, and **Run** is refused (`409`, naming
each missing file) until every one is on disk.

## Jobs

One typed lifecycle, owned by `bundle.studio.service.JobService` and stored in SQLite:
`[awaiting_approval →] queued → submitted → running → succeeded | failed | interrupted | cancelled`. Only a paid job
starts awaiting approval (see [Paid generation](#paid-generation-higgsfield)). A ComfyUI job records its workflow, the
provider (`comfyui`) and its `prompt_id`, the API prompt submitted, the editor graph sent along as
`extra_data.extra_pnginfo.workflow`, the requested parameters and the seeds used, ComfyUI's own start and end
times, ComfyUI's error text, and its outputs.

- **Progress** is never estimated. For a job Studio queued, it comes from ComfyUI's WebSocket under Studio's own
  client id. ComfyUI sends a prompt's progress only to the client that queued it, so for a job queued from ComfyUI's
  page Studio reads the messages it relays to that page under `/comfy/ws`. A running job shows its current node and
  steps, the nodes done (or taken from ComfyUI's cache) out of the prompt's total, and a bar filled to that fraction;
  a download shows its bytes. The end state comes from ComfyUI's history.
- **Jobs queued in ComfyUI itself**: Studio follows ComfyUI's queue for as long as it runs. Each prompt another client
  queued (ComfyUI's own page, a script) becomes a Studio job from `comfyui`, with the prompt and the editor graph it
  was queued with, so its run, progress and outputs show on Home and the Jobs page like any other job's. It
  is never queued again: Studio only reads ComfyUI's queue and history.
- **Reconciliation**: when Studio starts, each time it reconnects to ComfyUI, and each time ComfyUI announces a queue
  change, every unfinished job is checked
  against ComfyUI's queue and `/history/{prompt_id}`. A job ComfyUI finished takes ComfyUI's state; a job ComfyUI no
  longer knows (it restarted) becomes `interrupted`; a job Studio never handed over becomes `interrupted` too.
  Nothing is resubmitted: **Run again** is an explicit action, and draws new seeds only where `-1` was asked.
- **Outputs are never copied**: a succeeded job references each file where ComfyUI wrote it under the output
  folder (relative path, size, SHA-256, media type) and Studio serves it from there. Paths resolve strictly inside
  the output folder, symbolic links included.

| Route | Answer |
|---|---|
| `GET /api/workflows`, `GET /api/workflows/{name}` | The library; one workflow with its API prompt and detected inputs |
| `PUT /api/workflows/{name}` | Store `{"api": ..., "graph": ...}`; `422` with the export hint for an editor-only file |
| `POST /api/jobs` | Run `{"workflow": name, "values": {"<node>/<input>": value}}`, or an edited `"prompt"`; `201` with the job. `{"provider": "higgsfield", "model": slug, "values": {...}}` creates a paid job awaiting approval at Higgsfield's estimate (`503` not configured, `422` refused inputs). `{"provider": "download", "model": "<catalog id>"}` installs a catalog entry (`409` already installed or installing). A workflow that loads a missing model is refused with `409` |
| `GET /api/jobs?state=...&provider=...` | Newest first, optionally of the given states and providers (each repeatable) |
| `GET /api/jobs/{id}` | The job, with the submitted prompt |
| `POST /api/jobs/{id}/cancel` | Drops a queued job from ComfyUI's queue; interrupts a running one, which ends `cancelled`. A paid job is cancelled before approval or while Higgsfield has it queued; once Higgsfield started it, `409` |
| `POST /api/jobs/{id}/estimate` | Asks Higgsfield again for the price of a job awaiting approval |
| `POST /api/jobs/{id}/approve` | `{"usd": "<the estimate shown>"}`: reserves it and sends the job; `403` outside the budget, `409` when the estimate changed |
| `POST /api/jobs/{id}/rerun` | A new job with the same request |
| `POST /api/jobs/{id}/open-in-comfy` | Stores the job's graph in ComfyUI's `workflows/studio-open/` and returns the link that opens it |
| `GET /api/jobs/{id}/assets/{n}` | Output `n` (range requests for seeking; `?download=1` to save): `404` unknown job or output, `409` job not succeeded, `410` file gone |
| `WS /ws/jobs` | Every job change, as the job view above |
| `GET /api/models` | The curated Higgsfield models with their inputs, and whether Higgsfield is configured |
| `GET /api/catalog` | Every catalog entry with its license, files, state on this host, the workflows that load it and its running install; then the unknown model files on disk |
| `POST /api/catalog/verify` | Hash the catalogued files not verified yet, in the background |
| `GET /api/budget`, `PUT /api/budget` | The switch and caps (`PUT` sets them), committed spend today and this month, what is left, and the ledger |

```sh
curl -s -X POST http://192.168.1.20:8100/api/jobs -H 'Content-Type: application/json' \
  -d '{"workflow": "video_ltx2_3_t2v", "values": {"267:266/value": "a red fox at dawn", "267:237/noise_seed": -1}}'
```

## Storyboards

The **Storyboards** page plans a sequence by hand: create and name a board, add shots, and put them in order. Each
shot has a title, notes, a workflow from the library and that workflow's inputs (the same fields as its Workflows
page); saving checks the inputs against the workflow, so a wrong value is refused (`422`) when it is typed, not when
it runs. Boards live in `storyboards.sqlite3` next to the job store, one row per board with its shots in their
explicit order; a re-order names every shot exactly once (`409` otherwise), and a refused edit writes nothing.

Nothing runs until the operator presses **Run shot** on a shot: the card saves the shot, then submits what was stored
through the job service, as any workflow run (models checked, seeds of `-1` drawn, same-origin only, ComfyUI on this
host; storyboards never create paid jobs). The job names its shot (`shot`) from its first write, so a shot's attempts
are exactly the jobs that name it, with their live state and progress from the job stream, their errors and their
outputs. **Run again** submits the shot again as a new attempt: earlier attempts and their results stay, each opened
directly from the shot (the job's asset route) or from its job page. **Run again** on a job page is another attempt of
the same shot. Removing a shot takes it off the board; its jobs stay on the Jobs page.

| Route | Answer |
|---|---|
| `GET /api/storyboards` | The boards, most recently changed first, with their shot counts |
| `POST /api/storyboards`, `PATCH /api/storyboards/{id}` | Create `{"name": ...}` (`201`), or rename; `422` for an empty name |
| `GET /api/storyboards/{id}` | The board, its shots in order, each with its attempts (job views, oldest first) |
| `POST /api/storyboards/{id}/shots`, `PUT .../shots/{shot}` | Add (`201`) or save `{"title", "notes", "workflow", "values"}`; `404` unknown workflow, `422` inputs it does not have or cannot take |
| `DELETE /api/storyboards/{id}/shots/{shot}` | Take the shot off the board |
| `PUT /api/storyboards/{id}/order` | `{"shots": [ids]}`: every shot once, in the new order; `409` otherwise |
| `POST /api/storyboards/{id}/shots/{shot}/jobs` | Submit the saved shot: `201` with its new job; `409` without a workflow, and the job API's refusals |

## Portalis

The **Portalis** page exchanges files with other devices through [Portalis](https://portalis.live), directly and
encrypted. The browser only shows it: the computer running Studio sends, receives and keeps the files.

- **Receive**: paste a share link, choose files, **Download**. They are saved in the folder the page names. **Save to
  this device** copies a verified file to the device showing the page; it is always a download, never opened by the
  browser, because a sender chose its name and content. **Use in Montage** makes the collection a Montage project with
  every file, without fetching again what is here.
- **Share** (with `BUNDLE_STUDIO_PORTALIS_SHARE=1`): choose finished job results or received files, by their ids; no
  request names a path. Files are read where they are and must stay there. **Show link and QR code** builds a link from
  this host's addresses of that moment. Whoever holds it can download the collection, so Studio never stores or logs it.
  Sharing stays on the local network and works while Studio runs; a restart resumes it.
- **Stop sharing** and **Remove from list** forget a collection. No file is deleted.

Studio has no login: whoever can open it can use this page, as they can already download its results.

**Installing it.** Once, in Studio's environment; then restart Studio:

```sh
bundle install portalis
```

It downloads the `portalis-peer` wheel for this computer (Linux x86_64 or arm64, macOS on Apple silicon) from a release
of the private PortalisApp repository, so it needs the GitHub CLI logged in to an account that can read it. Only a file
with the digest pinned in `bundle/install/portalis.py` is installed. Reinstalling `thebundle` keeps it. The peer is one
per process and per folder; never point `BUNDLE_STUDIO_PORTALIS` at the Portalis app's own folder.

To publish a new version: build the wheels as PortalisApp's `portalis/rust/backend/crates/python/README.md` says, attach
them to its release `portalis-peer-v<version>`, then update the version and digests in that file.

`tests/studio/test_exchange_portalis.py` runs two Studios that exchange a file, and
`tests/studio/test_montage_portalis.py` runs Montage against real Portalis senders (the backend's `python_test_seeder`
fixture) when `PORTALIS_TEST_SEEDER` names it.

| Route | Answer |
|---|---|
| `GET /api/portalis` | Whether the peer is open and why not, whether it may share, the download folder, every collection |
| `POST /api/portalis/links` | `{link}`: its collection; `422` a text Portalis refuses, `503` without a receiver |
| `POST /api/portalis/collections/<id>/download` | `{entries}`: download exactly these files |
| `GET /api/portalis/collections/<id>/files/<entry>` | A verified file, as a download; `409` before it is verified |
| `POST /api/portalis/collections/<id>/pause` | `{paused}` |
| `POST /api/portalis/collections/<id>/montage` | The Montage project of a received collection |
| `DELETE /api/portalis/collections/<id>` | Forget it; no file is deleted |
| `GET /api/portalis/sources`, `POST /api/portalis/shares` | The files that can be shared; `{name, sources}` shares them, `403` when this host only receives |
| `POST /api/portalis/collections/<id>/invitation` | `{link, qr}`, built for this answer; `409` until the files are ready |
| `/ws/portalis` | Every collection, at each change |

## Montage

The **Montage** page imports media shared with [Portalis](https://portalis.live) into a project on this host. Paste a
Portalis share link: Studio's Portalis receiver opens it and lists the collection's files, and nothing is downloaded
until **Import files** on the project page. Each file joins the project's library once the receiver reports every piece of it
verified; until then its tile shows the verified bytes, and the project its transfer rate. A library tile shows the
file's preview and facts (size, media type, displayed size, duration) and opens the original in a player.

**Portalis owns the transfer.** The receiver is the `portalis-peer` Python binding over the Portalis app's own Rust
backend: it admits the invitation, fetches the file list from the senders the invitation names (it never listens,
announces or uses the DHT), downloads, verifies every piece and, after a restart, re-checks what is on disk and resumes
on its own. It keeps the invitation, its engine state and the received files in `BUNDLE_STUDIO_PORTALIS`
(`state/`, `output/`, mode `0700`). Studio never stores, logs or returns a share link: the link travels only in the
body of `POST /api/montage/links`, and a refusal quotes only the receiver's reason. Studio reads the receiver only
from worker threads, so the web server never waits on it, and asks it to download once per collection. The receiver is
the one the [Portalis](#portalis) page uses, opened once by `exchange.py`.

**One project per collection.** A project is keyed by the identity the receiver gives the collection, the same for
every invitation to it, and unique in `montage.sqlite3`; each file of it is one media record, unique within its
project. So the same link pasted again, a fresh link to the same collection, or several at once open the same project
and its files, with no second record and no second download, while two collections with the same file names stay two
projects. Projects and their verified media survive a reload and a Studio restart; the receiver's handles do not, so
Studio finds each project's collection again by its identity when it starts. A project whose collection the receiver
no longer holds asks for its link again.

**Originals stay where the receiver verified them.** Studio serves a file only by its media id, only once verified,
only inside the receiver's output folder and only while it has the verified length; it never copies or changes it.
Facts and previews are derived from the verified file (`media.py`): `ffprobe` for the kind, media type (by name, or by
content when the name says nothing), displayed size (rotation applied) and duration, and `ffmpeg` for a JPEG preview of
at most 320 px a side in `<data>/montage/thumbnails/`. HEIF/HEIC stills (known by the brand in their own bytes, not
their name) are read with `pillow-heif`, part of the `studio` extra, which bundles a libheif recent enough for iPhone
photos with a depth map: their displayed size, their preview, and once per original digest an upright JPEG (at most
4096 px a side, `<data>/pictures/`) that analysis and rendering hand FFmpeg in their place, which reads only their coded
tiles. The digest, the identity and the provenance stay the original's. A file nothing can preview stays in the
library, with its facts and a "No preview" tile. An empty file has nothing to transfer: it is listed, never downloaded.

| Route | Answer |
|---|---|
| `GET /api/montage` | Whether the receiver is open (and why not), its backend version, and every project, newest first |
| `POST /api/montage/links` | `{"link": ..., "name": ...}`: `201` with a new project, `200` with the collection's existing one (it keeps its name); `422` a text the receiver refuses, `503` without a receiver |
| `GET /api/montage/projects/{id}` | The project: its collection's phase, verified and total bytes, rate, and each file with its state, facts and preview |
| `POST /api/montage/projects/{id}/import` | Import every non-empty file; a repeat changes nothing; `409` when the receiver no longer holds the collection |
| `GET /api/montage/media/{id}` | A verified original (range requests for seeking; `?download=1` to save): `404` unknown, `409` not verified yet, `410` no longer where it was verified |
| `GET /api/montage/media/{id}/thumbnail` | Its JPEG preview; `404` when it has none |
| `POST /api/montage/projects/{id}/analyze` | Analyse every verified picture and sound file as jobs; files already analysed or being analysed are kept |
| `GET /api/montage/projects/{id}/analysis` | The project's versioned analysis manifest (below) |
| `GET /api/montage/media/{id}/keyframes/{n}` | Scene `n`'s keyframe, a JPEG from the proxy |
| `GET /api/montage/projects/{id}/moments` | The ranked segments, the reference selection and their comparison ([Best moments](#best-moments)) |
| `GET`, `PUT /api/montage/projects/{id}/reference` | The owner's reference selection and its revision; a `PUT` names the revision it edits (`409` otherwise) |
| `POST /api/montage/projects/{id}/timeline` | `{"soundtrack": <media id>, "target": {...}}`: plan a montage ([Timeline](#timeline)); `201` a new revision, `200` the one the same inputs made, `422` why not |
| `GET /api/montage/projects/{id}/timeline`, `…/timelines`, `…/timelines/{n}` | The latest timeline revision, the list of revisions, revision `n` |
| `WS /ws/montage` | Every project change, as the project view above |

### Analysis

**Analyze files** on a project page runs one `analysis` job per verified video, still or sound file, in Studio's job runtime
(the Jobs page shows each, with its stage, its manifest and proxy as outputs, Cancel and Run again), one at a time and with
FFmpeg at a lower CPU priority and `threads` threads. The project page then lists each file's scenes: its keyframe, the
range of the file's own time it covers, its measurements and its description; **Play** plays exactly that range, from
the video's proxy (H.264, upright, on the original's clock, so an HEVC original plays in any browser). Times are seconds from the start of the source as a player presents it; `start_s` maps them back to the
container's timestamps.

| Stage | What it derives (`analysis.py`) |
|---|---|
| identity | The SHA-256 of the original, cached by path, size, mtime and inode: the same file in two projects is one source |
| probe | `ffprobe`: kind, streams, coded size, display rotation and displayed size, fps, duration |
| proxy | A small upright H.264 copy (640 px, at most 30 fps, mono AAC) on the source's clock, or a JPEG for a still |
| scenes | FFmpeg's `scdet` on the proxy (threshold 10); a cut within 0.5 s of the last one does not open a scene |
| signals | Frames sampled at 4 fps, 320 px gray: mean luma, crushed and clipped fractions, Laplacian variance (sharpness), the camera's move by phase correlation (unknown, not still, when the correlation peak is below 0.1), the residual change once that move is undone (motion), and its jitter (shake, stability) |
| fingerprints | The proxy at 2 fps as 16×9 RGB thumbnails (`.npy`, uint8), to tell whether two ranges show the same picture |
| attention | Per sampled frame (4 fps, 320 px gray): where the detail (gradient magnitude) and, past a 0.5 luma change, the motion (weighted 0.65) that stand out above the median column and row gather, as the centre `x`, `y`, the spread across the width, and a confidence (0 for a flat, evenly textured or noisy frame, or a camera move that changes everything). It is what a reframe keeps in view; it is not face detection |
| audio | The original's sound, mono 16 kHz, aligned to source timestamps. Windows are up to 0.5 s, split at scene boundaries, and carry RMS and peak dBFS and spectral centroid. A delayed start or internal gap is silence; a scene beyond the decoded audio has no audio measurement. |
| keyframes | One still per scene, at its middle |
| semantics | Each keyframe described by `qwen3vl_8b_int8_convrot.safetensors` through ComfyUI's `TextGenerate` (greedy), and the description embedded: the mean of that model's `CLIPTextEncode` hidden states, L2-normalized (4096 dims) |

Each stage's file lands in `<data>/analysis/<sha256>/` under a key over its version, the configuration it reads, the
FFmpeg/NumPy versions, the keys of the stages it reads and, for semantics, the model, its catalog digest and the
ComfyUI version. A stage whose file exists is never run again, so Run again after a restart recomputes nothing, a
stopped job resumes at its first missing stage, and changing a project, a profile or a soundtrack reuses everything.
A source analysed before a stage existed gains only that stage's file (and a new manifest) when its analysis is run
again.
Originals are only read; keyframes are uploaded to ComfyUI's input folder under `studio-analysis/`, and the
conditioning ComfyUI saves for an embedding is read and removed. No model is downloaded: without the model in ComfyUI,
or with ComfyUI down or answering in a form Studio cannot read, the manifest lists descriptions as unavailable with the
reason, and the next run fills them. Any other error ends the job `failed` with its type and message (never left
`running`), and Run again starts again from the stages already on disk.

The project manifest (`version` 1) lists every verified file by `media_id` and `sha256` with its state (`succeeded`,
`failed` with the tool's error, or `unsupported` for a file with no picture or sound), probe, orientation, scenes
(`start_s`, `end_s`, `keyframe_s`, `cut_score`, metrics, `description`, `embedding` row), the semantics provenance, each
stage's key and what is `unavailable` (no sound stream, descriptions off or failing). The per-source manifest it names
also holds the sampled signals and audio windows; `embeddings` names the `.npy` file (float32, one row per described
scene).

### Best moments

Once a project's analyses have finished, its page ranks the footage (`moments.py`, `GET
/api/montage/projects/{id}/moments`). Each scene up to 6 s is one segment; a longer one is cut into equal segments of
about 4 s, so a long take is scored piece by piece. Sound files are not shots and are left out, with that reason.

| Score | From |
|---|---|
| quality | sharpness (log scale, 20 → 400), exposure near the middle, camera steadiness (unknown counts as 0.7) |
| action | the 75th percentile of residual motion in the segment, full at 15 |
| sound | the segment's loudness against its clip's median window, ±6 dB; left out for silent or soundless files |
| expression | faces, people, expressions and mood words in the local description: an estimate, and its cues say so |
| moment | a sound onset (3 → 12 dB jump between windows) or a burst of motion against the clip's typical motion |
| distinct | 1 − the mean fingerprint likeness to every other segment |

A segment's score is 0.35 × quality + 0.65 × interest, where interest is the weighted mean (0.25, 0.2, 0.2, 0.2,
0.15) of the components it has evidence for; a still, quiet shot is not scored zero for having no motion or sound.
Segments under 1 s, blurry or featureless (sharpness below 20), too dark (mean luma below 8 % or 85 % crushed) or
overexposed (above 92 % or 60 % clipped) are rejected with that measurement. To be eligible, a segment must score at
least 0.35 **before** diversity penalties. Selection takes up to 12 in greedy order, penalizing likeness to what is
already picked (from half alike) and subtracting 0.08 per pick already taken from the same file. A segment 85 % alike to
an existing pick is still rejected as its near-copy. Diversity can move a shot later without making it ineligible;
this can surface more distinct shots from one file when there are few other choices. Nothing here orders an edit.

The ranking (`scorer` `moments-5`) names each source's manifest file and lists every segment by a stable id (the file's
media id and start, unique even for the same bytes imported twice), its range of source time, score components, cues,
rank and rejection. It is written to `<data>/montage/moments/<project>/` under a key over the scorer version, its
configuration and those manifests, so the same analysis gives the same file and a re-analysis gives a new one.

The owner's reference selection (`PUT /api/montage/projects/{id}/reference`: ranges of a project's files marked
`highlight` or `unusable`, with a `group` for ranges that are one moment) is kept in its own table and never read by the
ranker. `GET` reads it with its `revision`; a `PUT` names the revision it was edited from and is refused with `409` once
another save came first, so an edit from an unloaded or stale copy cannot drop saved ranges. With highlights in it, the
page compares the ranked picks and a cue-free baseline (as many segments, evenly spaced over all footage) in the same
dimensions: highlights hit, coverage, precision, duplicates and unusable picks, listing each miss, duplicate and
unusable pick.

### Timeline

**Make the edit** on a project page (`POST /api/montage/projects/{id}/timeline` with `{"soundtrack": <media id>, "target":
{"width": 1080, "height": 1920, "fps": 30, "duration_s": 30}, "title": "Summer Fest"}`, those being the defaults but
the optional title of one to six words) plans a montage of the ranked
moments cut to one of the project's sound files, and keeps it as the project's next revision (`201`). The same ranking,
soundtrack analysis, target and director find the revision they made before (`200`), byte for byte; `GET …/timeline`
reads the latest, `GET …/timelines` lists them and `GET …/timelines/{revision}` reads one. A refusal (`422`) says why:
no usable segment that can fill a frame, a target that rounds to zero frames, a soundtrack shorter than the montage,
or a file without sound. A refusal creates no revision. Nothing is rendered here.

**The contract** (`timeline.py`, `kind` `bundle.studio.timeline`, `version` 3) counts every time in ticks, 30 000 to the
second. The `fps` field is a positive integer that divides 30 000 exactly (e.g. 24, 25, 30, 50 and 60). `assets` name the immutable
sources by media id and SHA-256, with the displayed size, `picture: {start, end}` for used video streams, and
`duration` for the soundtrack asset’s decoded audio extent. Picture and audio are separate even if the same file
supplies both. `video` is the ordered clips,
which tile `[0, duration)` exactly on frame boundaries, each playing `[source_in, source_out)` of one asset at normal
speed unless a speed effect remaps it (a still holds), with crop keyframes over the displayed picture (fractions, linear between keyframes), its own
sound's gain under the music (or muted) and why it was chosen; `soundtrack` places `[source_in, source_out)` of the
music on the output with its fade; `markers` are the beats, downbeats, drop and cuts; `effects` and `fallbacks` (v3)
are the planned effects and the ones left conventional, below; `provenance` names the director,
its configuration, the ranking, analyses and soundtrack analysis it read, the key over them and each decision. A
timeline that breaks a rule does not load: clips must tile whole frames, picture sources need positive displayed
dimensions, cuts must stay inside measured picture bounds, soundtrack placements must stay inside decoded audio,
crops must stay inside the picture at the target aspect ratio, and gains must be finite. Source zero is the container
start, as for FFmpeg input seeking. Read the first non-cover picture (`0:V:0`) and first audio stream (`0:a:0`).
The director will not use video without measured bounds. **Analyze** refreshes older probes explicitly; changing only
the target or soundtrack never refreshes footage. Historical v1 revisions still load for inspection, but must be
re-directed for rendering: their generic duration can outlast the picture. Version 2 plans (no effects) still render.

**The soundtrack** is analysed on its own (`soundtrack.py`), into `<data>/montage/soundtracks/<sha256>/` with its own
identity cache beside them, never touching the footage's analysis: mono 22.05 kHz from FFmpeg; onsets by spectral flux over 24 log-spaced bands; the
tempo by the onsets' autocorrelation over 60–200 BPM, weighted towards 120; beats by dynamic programming (Ellis 2007);
each beat's loudness and its energy, 0–1 between the track's 10th and 95th percentiles; downbeats as every fourth
beat on the strongest phase (an estimate); and drops, beats after which the next bar is 6 dB or more louder than the
two bars before.

**Capture order** comes from the verified original: EXIF DateTimeOriginal (including HEIF, offset and subseconds),
or QuickTime capture date / container creation time for videos. Zoned times are normalized to UTC; an otherwise
valid unzoned value is treated as UTC for sorting, not confirmed as UTC capture time. Undated sources follow dated
sources, ordered by filename (casefolded, then original spelling), digest and project media ID; filesystem/download
mtime is never used. Offsets increase within a video. Existing imports refresh these media facts without reimport
or frame reanalysis; a newly directed edit gets a new revision without rewriting old timelines or exports.

**Burst stills** are filtered before the ranked selection, including its non-selected fallbacks. Exact copies use the
original's digest. For visually close stills, the ranker correlates upright RGB fingerprints (0.84 or more, whatever the
exposure, at the best small shift), requiring a similar aspect ratio, enough spatial detail and no more than ten seconds
between known capture times; if a date is missing, only very close unshifted matches qualify. The best usable
technical-quality representative is kept; duplicate and rejected originals remain available in the project.

**The director** (`director.py`, `director-7`) records these local decisions in the plan:

| Decision | Rule |
|---|---|
| Music | Start on the beat that puts the strongest drop 40 % into the montage (or the first beat); fade out over 1 s |
| Rhythm | Prefer beat cuts (every 4 when quiet, 2 when lively, 1 at its loudest) and cuts at drops; otherwise prefer even cuts. Hold a still continuously or adjust cut points when necessary to stay in capture order without replaying footage. |
| Story | Walk forward through distinct usable footage. If there are surplus shots, prefer calm clean openings, lively drops, expressive closes and the ranking's selections without reordering. If the available video cannot fill the requested length, the plan and one-click production report a shorter edit. |
| Range | A lively shot takes the most eventful stretch of its segment, a calm one the middle. Segments are not replayed. |
| Reframe | Crop the displayed picture to the output's aspect ratio, following the attention track when 60 % of the shot's samples are sure of it (confidence ≥ 0.35), smoothed and panning at most a quarter picture per second; otherwise, and for a file analysed before attention was measured, centred |
| Sound | Each shot's own sound 18 dB under the music; a silent or soundless file is muted, and so is a shot whose speed changes |
| Motion | Where the last shot ends on a camera move, the next starts on a stretch moving the same way (cosine ≥ 0.7 over 0.5 s of the analysis' pans) when its segment has one: a motion-matched cut, its similarity in the clip's `match` |

**Effects** (`effects.py`, part of the plan and its key, restrained by default) are conventional and local: no model
and no generated picture. Each is a validated, serializable record timed in output ticks and, where it follows the
music, cued to the beat, downbeat or drop (snapped to the nearest frame) it lands on. Where an input does not fit, the
plan names a `fallback` and the plain picture plays:

| Effect | Where | Falls back when |
|---|---|---|
| `speed` | The drop's shot opens in slow motion (half speed from a 60 fps source; as slow as its frames allow, down to 0.8×) for up to two beats (at most half the shot) and ramps back to 1× in four steps; the shot before speeds up to 1.5× into the drop. The shot's own sound is muted and its framing held | the source has too few frames per second to slow (e.g. 30 fps for a 30 fps montage), or its segment has too little source to speed up |
| `zoom` | A slow 1.06× push-in on the opening and closing shots and on stills that fill the frame (photo animation); a seamless 1.25× zoom across up to two lively downbeat cuts (out of the last shot, out of the next one's centre, 6 frames each); a 1.04× pulse on downbeats where the music is loudest | the framing would show more than 4 output pixels per source pixel, or a cut has a still |
| `parallax` | A still far from the frame's shape (20 %) is shown whole, 90 % of the frame, over its blurred enlarged copy; the copy drifts 3 % of the frame's width and the still twice that, the same way | the still would be enlarged more than 4× |
| `flash` | The strongest drop's cut lifts the brightness by 0.45, back over 6 frames | the music has no drop |
| `title` | The owner's words, one per beat from the first beat, each popping in, held four beats and gone before the drop | without a beat the words come every 0.5 s; left out when the words do not fit before the drop |

Effects read only the analyses the director already reads (the footage's pans, frame rate and size; the soundtrack's
beats, downbeats, energy and drops), so they reuse every cached analysis and give the same plan for the same inputs.

Only the soundtrack is ever analysed for a plan. The footage's existing visual analyses are reused across edits. A
new ranking or timeline decision version makes a new plan without invalidating the earlier revisions.

### Render

**Quick preview** and **Export full quality** on a project page (`POST /api/montage/projects/{id}/renders` with `{"revision":
<n>, "profile": "preview" | "final", "acceleration": "auto" | "cpu", "grade": {...}, "transition": {...}}`) make one
saved v2 or v3 revision into an MP4 as a `render` job in Studio's job runtime (`202` with the job; the same request while it
is unfinished is that job). `GET …/renders` lists the project's renders; the job's assets are the MP4 and its
`render.json`, served with range requests, and the card plays the newest one. A v1 revision is refused (direct it
again), and so is one whose sources are no longer where the receiver verified them.

| Parameter | Values |
|---|---|
| `profile` | `preview`: a third of the timeline's frame (360×640 for 9:16), fast encode; `final`: the timeline's frame, high quality |
| `acceleration` | `auto`: NVENC encoding and CUDA decoding when a real probe encode and decode succeeded on this host, else libx264; `cpu`: libx264, software decoding |
| `grade` | FFmpeg `eq`: `brightness` −0.3–0.3, `contrast` 0.5–1.5, `saturation` 0–2, `gamma` 0.5–2; default contrast 1.05, saturation 1.1 |
| `transition` | `{"kind": "cut", "frames": 0}` (default) or `{"kind": "dip", "frames": 1–15}`: picture and the clips' own sound dip through black that many frames each side of every cut; no cut moves and the soundtrack plays through |

`render.py` (`renderer-4`) cuts each clip from its original with input seeking on the container clock, the first
non-cover picture (`0:V:0`) and first audio stream (`0:a:0`): exactly its frames at the output rate (remapped first by
its speed effect: `setpts`, then `fps`), cropped along its keyframes (pans; a crop that changes size is refused) or,
when zoomed, framed to sub-pixel precision about the crop's centre (`perspective`, eased per frame), or laid out in
two layers for parallax (`crop`, `gblur`, `overlay`), scaled, graded, flashed (`eq`), titled (`drawtext` with the
host's DejaVu Sans Bold from fontconfig; without it, the title is left out and `render.json` names that fallback)
and faded, with its own sound at its gain (or
silence) cut to exactly its samples, into a **render unit** (H.264 and 48 kHz PCM) under `<data>/renders/units/`. A unit
is named by the SHA-256 of the source's digest, the clip, the output size, grade, fades, the effects over it (in frames
from its first, so a shot planned twice with the same effects is one unit), encoder and FFmpeg build, and
is published only once FFprobe counted its frames and samples; every later render that names it reuses it (a damaged
one is encoded again). The montage mixes the soundtrack (its range, gain and fades) over the clips' sound and
encodes it AAC on its own pass, then joins the units without encoding the picture again, and is published as `<data>/renders/<job>/montage-<profile>.mp4`
only once FFprobe confirmed H.264 at the profile's size, the timeline's frame count, AAC at 48 kHz and the duration.
Its `render.json` records those measurements, the revision and timeline key, every parameter, the probed acceleration
and its checks, the sources by path, size and digest, which units were reused, the effects it drew and every fallback.

Progress is FFmpeg's own `-progress` time: one step per clip and one for the montage. **Cancel** kills FFmpeg at once;
the partial file is removed and finished units stay. Studio stopping does the same and leaves the job running, to
resume on the next start from its verified units; an interrupted unit starts over (nothing resumes inside an encode).
Originals are only read.

**A representative flow**, with the production entry points only: paste a Portalis share link on the Montage page,
**Import files**, **Analyze files**, **Make the edit** to a soundtrack at 9:16 for 30 s (with a title, if wanted), then **Quick preview** and **Export full quality**; or
`POST /api/montage/links`, `…/import`, `…/analyze`, `…/timeline`, then `…/renders` for each profile.

### Local generated transition

In **Video → Between shots → One AI transition**, Studio may replace 25 picture frames around **one** cut at 30 fps. It chooses
an eligible pair of video shots from the saved timeline (different sources first, then a downbeat, then room for
both shots). It works from the exact reframed and graded endpoint frames of the conventional render. The plan,
originals, cut timestamps and audio never change. The normal cut is the fallback.

The deployed Qwen/SeedVR2 image and Wan text-to-video templates do not take two endpoint frames. The existing LTX
text-to-video template has only a single image-conditioning branch. Studio ships a separate *local* API workflow,
`video_ltx2_3_bridge`, using the same installed LTX-2.3 FP8 checkpoint, distilled LoRA and Gemma text encoder. It
uses first and last frame guides plus a weak blended midpoint guide, one 8-step pass, no upscaler and no prompt
enhancer. There is no model download, off-host media transfer or paid-provider path. Studio only sends frames to
its bundled graph (never one uploaded to the library); a missing workflow, missing/unverified model or busy provider falls back.

The generated clip is a normal Studio ComfyUI job. Studio checks its H.264 stream, exact frame timestamps and full
decode, the RGB gaps at its ends, exposure and sudden motion. For a likely persistent subject, it also compares
colour appearance in the centre of the frame. This is a conservative proxy, not person recognition or a guarantee
against every visual defect. `render.json` explains acceptance or fallback and records the selected interval, both
endpoint hashes, the workflow hash, model hashes, runtime, seed and job id. The accepted asset is checked by digest
before reuse; endpoints and the verdict are kept under the render cache's `bridges/` folder. This is an opt-in render
setting (`"generated": {}`); ordinary cut and dip renders still work as before. At most one bounded 25-frame
attempt runs at a time through the render worker, with a two-minute wait for the local generation job. While the
job is pending, the render worker waits at least half a second between history polls. Unreadable history fails only
the generation job; the montage publishes the conventional cut with the reason, and a later render can try again.
An unusable event timestamp is treated as missing metadata; it does not change the provider's recorded outcome.

### One-click production

**Make montage** on the Montage page takes one Portalis share link (or a project already open) and five choices, and makes
the finished montage with no further step: `POST /api/montage/productions` with `{"link": ..., "profile":
"festival", "duration_s": 30, "aspect": "9:16", "engine": "local", "soundtrack": "auto", "output": "final"}` answers
`202` with one `production` job in Studio's job runtime (the same request while it is unfinished is that job). The
link goes only to the receiver, as for **Open link**. `GET /api/montage/production` lists the profiles with every value
they set, the durations, frames, engines and stages; `GET /api/montage/projects/{id}/productions` lists a project's
productions, newest first.

| Stage | Runs | Checkpoint |
|---|---|---|
| import | **Import**, then waits until every non-empty file is verified and described | each file's media id and size |
| analysis | **Analyze**: an analysis job per file not analysed yet; a file that fails is left out with why; no analysable picture at all fails the production | the analysis job of each file, under the analysis configuration |
| soundtrack | The file asked for, or `auto`: the longest sound file, else the longest video with sound; or `soundtrack_link`, a YouTube video whose audio is fetched (below) | the file, why it was chosen, and the link |
| direction | **Direct** with the profile's director configuration, frame and length; a soundtrack shorter than asked plans the longest whole-second montage it carries, and says so | the revision and its timeline key |
| render | **Render** with the profile's grade and transition, `generated` for the local engine; an identical render that succeeded is the result | the render job, recorded before it is waited for; then the MP4's path, digest, units reused and the generated transition's verdict |

Each checkpoint is written on the job itself, with its key over the stage's version and what it read. When Studio
stops, the production stays `running`; on the next start it resumes after its last checkpoint, and a render it had
started resumes from its verified units as that same job, so a restart repeats no finished stage and makes no second
job or export. **Make montage** again with another profile, length or frame reuses every analysis (no analysis job runs),
plans a new revision and renders it; the same request again finds the render it made. The production's assets are its
render's MP4 and `render.json`, so the result is reproducible from that provenance. **Cancel** stops it and its
render; the job page offers no Run again (the API refuses it), because Produce already resumes from what is done.

| Profile | Cutting | Look |
|---|---|---|
| Cinematic | 1.5–5 s shots, a cut every 8 beats when calm, no pulses or zooms through cuts | dip through black (6 frames), contrast 1.12, saturation 0.92, gamma 0.95 |
| Festival | 0.6–2.5 s, every beat at the peak, up to 12 pulses and 3 zooms through cuts | cut, contrast 1.1, saturation 1.25 |
| Travel | 0.8–3.5 s, the director's default pacing, up to 4 pulses | cut, brightness 0.02, contrast 1.05, saturation 1.15 |
| Emotional | 1.2–6 s, a cut every 8 beats when calm, four beats of slow motion at the drop, no pulses | dip (10 frames), contrast 0.95, saturation 0.9, gamma 1.05 |
| Commercial | 0.6–2 s, every other beat when lively, up to 6 pulses and 2 zooms through cuts | cut, contrast 1.15, saturation 1.15 |

**A soundtrack from YouTube**: with `soundtrack_link` (a `youtube.com/watch?v=`, `youtu.be/` or shorts link; any
other text is refused with `422`), `yt-dlp` (the library in Studio's environment, part of the `studio` extra: a
distribution's command is usually too old for YouTube) fetches the video's audio only, at most 15 minutes and 50 MB,
as `<data>/montage/fetched/<project>/<video id>.m4a`. It joins the project's library as a verified sound file (origin
`youtube`, with its link and title), is described and analysed as music like any other, and is never fetched twice:
the same video again is the same file. Only the link leaves this host. Use music you have the right to use.

**Engines** cost nothing and keep every file on this host: `local` (the default) adds the
[local generated transition](#local-generated-transition) where it fits best and keeps the plain cut, with the reason,
when it is refused or unavailable; on Cinematic and Emotional, whose cuts dip through black, it keeps the dips and
says so (a generated transition only replaces a plain cut); `conventional` uses no model at all. Production engines
never send Montage media off this host.

### Quality control and Portalis handoff

The render worker verifies its cached clip units against SHA-256 records created after a strict decode. A damaged
unit is re-encoded in place; intact units are reused. An invalid new encode gets one retry, then fails the job with
its clip number and timeline range. Older cache records without verification digests are upgraded by re-encoding
once. The final mux is checked before it becomes a job asset: H.264/AAC stream shape and lengths, picture and audio
presentation timing, strict decode of both tracks, decoded picture count, and decoded sample peak. It fails closed
on corruption, timing discontinuity or audio over full scale (+0.1 dBFS tolerance for AAC reconstruction).

The job's `render.json` contains the output digest, `qc.technical`, and `qc.repairs`; all ranges are half-open in
30,000 ticks per second. Near-black spans, scene change at cuts, the opening two seconds, planned continuity and
beat distance are review aids. They do not automatically fail an intentional dip, still, or off-beat cut, and they
cannot prove creative quality, perceptual A/V sync, or the absence of all visible artifacts. Watch the final cut
before handing it off. A technical failure with no safe clip-local repair (e.g. a bad mix) leaves no playable job
asset and tells the operator what to check. Production will not reuse an old export without current, byte-matched QC.

**Atlas to iPhone is an explicit Portalis share, not part of Produce.** On Atlas, use the final render job's
`montage-final.mp4` from the Studio render directory (the production's render checkpoint identifies that child job).
Use only the MP4 whose `render.json` has `qc.status: "passed"`, `profile.name: "final"`, and a matching output size
and SHA-256 (`sha256sum montage-final.mp4`). Do not share `render.json` (it can include source names), previews,
originals or the containing directory. Open the MP4 locally for a final check.

1. In a compatible Portalis app running on Atlas, create a collection draft with **only** that existing file. The
   app uses the local file as its source; leave it in place while sending. Use the collection's explicit Share action
   (Nexus `PublishDraft`), then select the **Wi-Fi** reach in the share panel. Wait for readiness and keep the sender up.
2. With the iPhone on the same supported LAN, scan the QR privately, select the MP4, tap **Download**, and play the
   completed file. Compare the verified receive size and, if the original bytes are accessible, their SHA-256.
   Record playback and digest evidence separately. A Photos re-export may differ from the original.
3. Keep the invitation on the devices or their private channel; do not put it in job input, shell arguments/history,
   screenshots, or logs. If the LAN reach or the app versions are not compatible, stop. Do not enable forwarding or
   switch to Internet reach as a workaround for this handoff.

Where Studio may share (`BUNDLE_STUDIO_PORTALIS_SHARE=1`), **Share** on the render's job page does step 1 without the app:
it offers that MP4 on the [Portalis](#portalis) page and gives the link and QR code. It is still the owner's explicit act;
no production publishes anything. A transfer between two test processes verifies exact payload bytes without certifying
iPhone or LAN reachability.

## Audio

Every audio page has fullscreen (`F`, with a focus-mode fallback) and a shortcut guide (`?`). Shortcuts leave
text fields, form controls and dialogs alone. `/` focuses search or link entry, `V` switches Music layouts, and
`Space` toggles local playback. On a track use Left/Right for five seconds and 1–8 to jump to hot cues. On Music,
`D` shows or hides the decks, A/L play them and Q/P are their cue buttons.

Radio keeps three views mounted: `1` Artist map, `2` Style tree, `3` Song mix. `/audio/styles` opens the second
view. Selecting a branch with tracks offers a station seeded with up to eight of its songs. Starting that mix uses
the existing similar-song lookup. Song Mix colours tracks by Camelot key, or by artist if the key is unknown.

`M` opens one playlist across the audio tools. The shared track card shows its source, opens YouTube, copies a
link with the lightning button, and uses `+` / `✓` to keep or remove a pick. The name and up to 100 track references
and display details live in this browser’s local storage for this Studio origin. Shuffle and Clear mix change the
suggestions, not the playlist. Add all keeps a batch in order. Mix from playlist uses up to eight picks. Only Create
playlist writes to Spotify or exports XML. Load on the decks uses up to two playable local files.

A missing drive is labelled on the card. The search icon checks for the original or a matching local file on demand,
then asks Spotify for a match by title and artist. Spotify opens its own player, subject to account and catalogue
availability. Streaming never makes a track a local file or a playable deck source.

For a DJ who uses rekordbox. Run Studio on the computer that holds the rekordbox library, with the `dj` extra
(`thebundle[dj]`), and open it at `http://127.0.0.1:8100`: browsers give MIDI, and Spotify its sign-in, only to a page of
this computer or of an HTTPS site. FFmpeg decodes and writes sound.

- **Music** (`/audio`): the library, by title, tempo (`128`) or Camelot key (`8A`). *Prepare cues* sets hot cues in every
  track that has none, from rekordbox's phrases: mix in, drop, break, second drop, and a mix out that leaves 16 bars.
  Choosing a Spotify playlist checks the local library and `New songs` without starting an export. *Open New songs* and
  *Check again* pick up audio you own. *Load on the decks* takes the first two distinct playable songs, and *Hot cues for
  rekordbox* preselects the playlist on Export. Check the XML file name and choose *Start* with *Automatic* on, then import
  the playlist from rekordbox xml in rekordbox. Spotify supplies the list, not the audio.
  Its *Export* leads to the page below, which writes an XML library, `rekordbox.xml` or another name the owner gives, which they import in
  rekordbox. It holds the playlists they choose (`exports.py`): all music with cues, those made in Studio, rekordbox's
  own, and folders of five songs or more. Each song goes with its cues, style and notes; a style only guessed from its
  artist stays out. Spotify's songs do too, because rekordbox takes files only.
  **Decks** opens two of them above the library, played from the screen or a controller, without sync. *Deck 1* and *Deck 2*
  on a local card, in My playlist, on the track page or beside the player's waveform load that file. On Music,
  loading one deck leaves the other playing. From another page the buttons open Music on the chosen deck.
  The controller's BROWSE and LOAD skip short samples. Echo, reverb, roll, gate and flanger follow each
  deck's beat; the FLX4's BEAT FX, SMART CFX and PAD FX play them. *Beatmatch analysis* compares both decks'
  positions on their beat grids for 10 seconds and gives the tempo difference, beat offset, bars and bass overlap, each
  with its meaning. An offset that moves has no value, and bars are not compared on a grid Studio estimated. There is no
  score; every measurement is kept. A deck stops the player and the player stops the decks; closed, the decks are
  silent. *Last played* sorts by rekordbox's history, which records what was loaded and when, not how it was mixed.
- **Export** (`/audio/export`) takes songs to rekordbox in five steps: *Get*, *Files*, *Beat*, *Cues*, *rekordbox*. *Get*
  takes one link or many to videos the owner may download, at any time, also pasted or dropped anywhere on the page, and
  writes MP4 (H.264, up to 1080p) and MP3, named and with their cover, to `YouTube` in the music folder. A list can also
  start from a Spotify playlist. The Beatport and Bandcamp icons open store searches. The checkmark between two arrows
  matches a song to a library file or changes the match. Studio recognises files in `New songs` by their tags or name. By itself each song goes on alone as soon as it can; with *Automatic*
  off the owner runs the steps. *Export other music* writes any other playlists.
- **A track** (`/audio/tracks/{id}`): its waveform in rekordbox's colours, its hot cues, what mixes after it, and *Make an
  edit*: parts left out or repeated, cut on the beat into a new AIFF with its own grid, phrases and cues.
- **Devices** (`/devices`): a controller drawn live from what it sends, its lights, and a training to find each control.

What it stands on:

- **rekordbox is only read.** `master.db` and its write-ahead log are copied to a private folder, opened there with
  `pyrekordbox`, and the copy is deleted. Grids, phrases and waveforms come from rekordbox's analysis files on this
  computer, so a track can be prepared while the drive with its music is unplugged. The one way back is the XML the owner
  imports; it carries the track's own details, cues and tempo so an import does not blank them.
- **A song rekordbox has not analysed** still plays. `grid.py` finds its tempo, beats and waveform, one song after the
  other in the background, or at once when a deck loads it. It is an estimate without key or phrases, its bars are not
  compared on the decks, and it never goes back to rekordbox, whose own analysis takes over as soon as there is one.
- **Heard time is not grid time.** rekordbox counts an MP3 from its first frame and a decoder from its first sound, up to
  some 25 ms apart, depending on the encoder. `waves.align` measures it per file from the attacks on the beats; decks and
  edits use the measured offset.
- **Spotify** gives names only. rekordbox encrypts the names of streaming tracks, which stay unread. Their titles come from
  Spotify's public oEmbed service, by track id and without an account. Signing in through the owner's own Spotify app
  (PKCE, no secret; the app's owner needs Premium) adds artists, playlists and Liked Songs, shown with rekordbox's tempo
  and key where it has the track. Spotify's terms allow neither mixing nor analysing its music: it plays in rekordbox.
  An account connected before a permission existed keeps working; the pages offer to allow what is missing.
  Disconnecting deletes the account and all it gave.
- **The radio** (`radio.py`) draws every song on a map of artists and makes Spotify playlists from it. `listenbrainz.py`
  asks ListenBrainz who made a song and who an artist is played next to, once and kept; the owner starts it, and only
  titles and artists' names are sent. A score counts by what it is to both artists, so superstars are not close to
  everybody. Type part of a name in Artist map to see local artists and songs, plus matching Spotify credits after
  three characters. Pick a result by click or with the arrow keys and Enter. Studio takes the full credit, then asks
  ListenBrainz about that artist’s recordings. Searching or expanding one artist does not opt into drawing the library.
  *Expand* follows their closest neighbours, including artists outside the collection. *Surprise me* starts a different
  station, away from the current neighbourhood when possible.
  *Familiar* draws from your library. *Explore* blends it with new songs. The second slider chooses how much of that
  new music should come from unfamiliar artists. *Deep discovery* requires all credits to be outside the library,
  including Liked Songs known to Studio. A sparse station can be shorter than requested. The map uses filled circles
  for the library and hollow circles for discoveries. Pick songs or add the mix to the shared playlist as usual.
- **Similar songs** (`similar.py`), in Radio’s Song mix, gather around the songs the owner picks, in the library or in
  Spotify's catalogue. Library songs are compared by styles, tempo and artist; new ones are by the artists people play next
  to the picked ones (ListenBrainz), searched in the owner's Spotify. Only the picked songs are looked up, and where nobody
  knows their artist, the library songs most like them. Picks go to the shared playlist: matched songs in Spotify, which
  rekordbox shows, and its files in the XML library with cues, genre and the reason as comment, since rekordbox takes no
  notes for Spotify's songs.
- **The style tree** (`styles.py`) places a song by the first that knows: the owner's choice, the folder it is kept in, its
  title, the releases it is on (Discogs), its sound, what its artist usually makes. A folder that names a family only is
  refined by the others. What is left gets the usual style of the owner's songs at its tempo, drawn as the guess it is.
- **Listening** (`player.js`): one bar for all audio pages. The list a song was started from is its queue, and both follow
  the owner from page to page. It plays the file, or Spotify's own player
  in a frame: the audio pages allow that one address in their policy, and none of Spotify's code runs in Studio.
- **The way to rekordbox** (`pipeline.py`) keeps one list, takes new links while it works, goes on after a restart, and tells the pages every change over
  `/ws/pipeline` as `RunEvent`, `SongEvent` or `StepEvent`. `matching.py` finds a song's file by title, artist and remix, and
  the owner can choose another. On track cards, *YouTube* opens the known video or a search for the artist and
  title in a separate tab. The lightning button copies the known video URL or, on click, asks YouTube for just the
  first result and shows its title. Check the version: the first result is a guess. If clipboard access is blocked,
  copy the displayed link manually. *Copy YouTube links* works on a Music playlist (even when filtered), My playlist,
  Radio, Song mix and the Export list. It keeps playlist order and repeats, looks up each distinct query once and
  reports missing positions. *Paste links* or ⌘V/Ctrl+V on Export keeps one URL per line for review. A long paste stays
  intact and shows the limit. Neither copy nor paste queues a download. Only submit links you have permission to use.
  The Downloads panel filters by All, Active, Done or Failed. During a transfer only the percentage and bar change;
  the cover and controls stay mounted.
  *Get* offers *Add links* until the owner supplies links, *View downloads* during a transfer and *Retry failed* after a
  failure. Disconnecting Spotify clears its list.
- **Workers** (`workers.py`) bound the heavy work whoever asks for it: 3 downloads, and by the processor's cores 1 or 2
  conversions and 1 to 3 beat searches at once. The rest waits in order, at most 200 videos, and downloads reserve the disk
  space they will need, so that together they still leave 2 GB free.
- **Sections** (`sections.py`) give cues to songs rekordbox has not analysed, from where the bass comes and goes. 6 of 10 of
  these cues sit on a section start of rekordbox's, 1 of 10 by chance, so the page says to check them by ear.
- **Downloads** (`downloads.py`) run through `bundle.youtube.ytdlp`, and a restart goes on with the queue. No account, cookie or token is used: where YouTube asks yt-dlp's usual clients to sign in, the player it lets other
  sites embed often still answers. That can end any day; then the video says why it failed, and nothing is tried again by
  itself. It needs Node or Deno beside `yt-dlp[default]`, and keeps 2 GB of the disk free. The sound is YouTube's, about 128
  kbps, whatever the MP3 says. Download what you have the right to.
- **Covers** are rekordbox's own copies, there even when the drive is not. Spotify's are loaded by the browser from Spotify,
  whole, uncovered and never kept, as its terms ask. A song without one shows a record in the colour of its key.
- **Names** (`names.py`): a file whose artist is only in its file name gets both back from YouTube, by the video id in the
  name, or from Deezer, when title, artist and length all agree. rekordbox and the files stay as they are.
- **Discogs** (`discogs.py`) gives its database away each month (CC0, 11 GB). `python -m bundle.studio.audio.discogs`
  reads it while it downloads, stores nothing, and hands a running Studio the styles of its songs. Run it again after
  adding music; until then new songs are placed by the rest.
- **Listening for style** (`listen.py`) uses the Music Technology Group's Discogs-EffNet model, downloaded when the owner
  grows the tree: its weights are for **non-commercial use only** (CC BY-NC-SA 4.0). `artists.py` sends artists' names,
  nothing else, to MusicBrainz. Spotify's music is never analysed.
- **A device is one file** in `bundle/studio/devices/`: controls with their place, MIDI messages, light and purpose. The
  pages and `midi.js` know no particular controller; adding one is adding its file.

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
and cancel jobs, edit storyboards and submit their shots, add workflows to the library, install catalogued models (only those, and never over an existing file), read
every job and its outputs, and use ComfyUI through `/comfy/`;
scripts use the same job API without a login. They also import Portalis share links into this host and read every
imported file. The same peers can change the budget and approve paid jobs: anyone who reaches Studio can spend up to the caps.
Telemetry, the workflow and job APIs, ComfyUI requests and every
WebSocket refuse other origins (`Origin` or `Sec-Fetch-Site: cross-site`), so a page on another site cannot read
them or queue a workflow from a peer's browser; request bodies are capped at 32 MiB. ComfyUI's own guard covers loopback hosts only, so this check is what protects it behind
Studio. `/comfy/` alone allows the inline and evaluated scripts the ComfyUI frontend needs. Never publish the port on a router or behind a public reverse proxy.
