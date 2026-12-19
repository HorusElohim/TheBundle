# ComfyUI Pod (NVIDIA)

ComfyUI built from a pinned release on a slim Python image, private by default, with a health check and
persistent data outside the image.

## Quick start

```bash
cd src/bundle/pods/pods/ai/comfyui
cp .env.example .env          # optional: every value has a safe default
bundle pods build ai/comfyui
bundle pods run ai/comfyui
bundle pods status ai/comfyui # starting -> healthy once the API answers
```

Open `http://127.0.0.1:8188` on the GPU host. Requires Docker with the NVIDIA Container Toolkit.

## Defaults and why

| Setting | Default | Reason |
|---|---|---|
| `COMFYUI_BIND` / `COMFYUI_PORT` | `127.0.0.1` / `8188` | Docker publishes ports past host firewalls such as ufw. Set a private address only trusted peers reach (for example a WireGuard or LAN address behind a firewall); never `0.0.0.0` on an exposed host. |
| `COMFYUI_CORS_ORIGIN` | empty (off) | With CORS any web page could drive the API, and custom nodes run code. Name one origin if a browser app needs it. |
| `INSTALL_CUSTOM_NODES` | `0` | Third-party nodes run arbitrary code: an explicit opt-in. |
| `COMFYUI_DATA` | `./data` | Holds `models`, `input`, `output`, `custom_nodes`, `user` and `cache` in one bind mount. The directory must exist: Docker would otherwise create it owned by root. |
| `COMFYUI_UID` / `COMFYUI_GID` | `1000` | The image runs as this user, so files in `COMFYUI_DATA` stay writable on the host. Set them to `id -u` / `id -g` of the data owner and rebuild. |
| `COMFYUI_VERSION` | `v0.49.3` | A ComfyUI git tag; also the image tag (`thebundle/ai/comfyui:<version>`). |
| `VRAM` | `auto` | ComfyUI offloads idle models (text encoder, the other Wan 2.2 expert) to host memory. `high` keeps them all in VRAM: Wan 2.2 14B then runs out of memory on a 24 GB GPU. |

Pinned in the `Dockerfile` as build arguments: `PYTHON_IMAGE` (`python:3.12.16-slim-bookworm`), `TORCH_VERSION`,
`TORCHVISION_VERSION`, `TORCHAUDIO_VERSION` and `TORCH_INDEX_URL` (CUDA 13.0 wheels, which need an NVIDIA driver
>= 580; ComfyUI warns that older CUDA builds run far slower on Ampere and newer GPUs). For an older driver, build
with `--build-arg TORCH_INDEX_URL=https://download.pytorch.org/whl/cu128`. Torch is installed before ComfyUI's
requirements, so only the pinned CUDA build is downloaded.

## Lifecycle and health

The image declares a `HEALTHCHECK` on `/system_stats`. `bundle pods status ai/comfyui` and TheBundle Studio
report one status per pod:

| Status | Meaning |
|---|---|
| `absent` | No container exists (never run, or `bundle pods down`). |
| `stopped` | Containers exist and exited cleanly. |
| `starting` | Running; the health check has not passed yet (up to 3 minutes on first start with custom nodes). |
| `healthy` | Running and answering. |
| `unhealthy` | Running but the API stopped answering. |
| `running` | Running, without a health check. |
| `failing` | Restarting, dead, or exited with an error, such as a failed custom node install. |

## Models

The container never downloads models. Put files under `COMFYUI_DATA/models/<kind>/` (`checkpoints`,
`diffusion_models`, `text_encoders`, `vae`, `loras`, …) before or while it runs; the folders are created at
start. `HF_TOKEN` exists only for custom nodes that fetch gated Hugging Face repositories, and every custom node
can read it.

## Benchmark

`bench/` holds a reproducible cinematic benchmark (Wan 2.2 14B and LTX-2.3 templates): runtime, peak VRAM, versions
and model checksums per run, with results from an RTX 3090. See [bench/README.md](bench/README.md).

## Custom nodes (opt-in)

With `INSTALL_CUSTOM_NODES=1` the start installs ComfyUI-Manager, VideoHelperSuite, AnimateDiff-Evolved,
CogVideoXWrapper, LTXVideo and WanVideoWrapper into `COMFYUI_DATA/custom_nodes`, then their Python dependencies.
Any failure stops the container (status `failing`), and the install is retried on the next start.
`CUSTOM_NODES_UPDATE=1` pulls the repositories on start. The node repositories follow their default branch: they
are not pinned like the image.

## Update

```bash
# bump COMFYUI_VERSION in .env (and the torch pins in the Dockerfile when needed), then
bundle pods build ai/comfyui
bundle pods run ai/comfyui
```
