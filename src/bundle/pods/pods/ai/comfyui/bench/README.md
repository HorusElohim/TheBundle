# ComfyUI cinematic benchmark

Reproducible timings of the ComfyUI pod on its GPU host. Each profile is an official ComfyUI template, exported to
API format from the pinned frontend (`workflows/*.api.json`), with the prompt, seed, output prefix and the inputs
listed in `bench.py` overridden. No custom nodes, no paid API nodes.

```sh
# on the GPU host, with the pod healthy, Studio serving and the profile's models in data/models/
python3 bench.py --list
BUNDLE_STUDIO_URL=http://192.168.1.20:8100 python3 bench.py ltx23-t2v
python3 bench.py --report
```

Every run is submitted as a Studio job (`POST /api/jobs` with the template's library name and the overridden API
prompt), so the benchmark goes through the shipped job path: its runs are listed on Studio's Jobs page with their
result player, and their outputs carry the template's editor graph. `BUNDLE_STUDIO_URL` defaults to
`http://127.0.0.1:8100`.

A profile runs twice: **cold** right after `POST /free` (models unloaded from VRAM, caches cleared; the files may still
be in the host page cache) and **warm** with the next seed. Each run writes `results/<UTC stamp>-<profile>.json`
with the ComfyUI, frontend, template and PyTorch versions, the server arguments, the GPU, the SHA-256 of every model
file the workflow references, ComfyUI's own execution time, peak VRAM (`nvidia-smi` every 200 ms, whole GPU), peak host
memory and swap (`/proc/meminfo`, page cache excluded), the Studio job id and the output paths under the pod's
`data/output/bench/`.

## Models

Downloaded once into `data/models/`, from the URLs embedded in the templates (Apache-2.0 for Wan 2.2; LTX-2.3 under
the LTX-2 Community License). The SHA-256 of each file is in every result.

| Profile family | Files | Size |
|---|---|---|
| Wan 2.2 14B T2V | `diffusion_models/wan2.2_t2v_{high,low}_noise_14B_fp8_scaled`, `text_encoders/umt5_xxl_fp8_e4m3fn_scaled`, `vae/wan_2.1_vae`, `loras/wan2.2_t2v_lightx2v_4steps_lora_v1.1_{high,low}_noise` | 38 GB |
| LTX-2.3 T2V | `checkpoints/ltx-2.3-22b-dev-fp8`, `text_encoders/gemma_3_12B_it_fp4_mixed`, `loras/ltx_2.3_22b_distilled_1.1_lora_dynamic_fro09_avg_rank_111_bf16`, `loras/gemma-3-12b-it-abliterated_lora_rank64_bf16`, `latent_upscale_models/ltx-2.3-spatial-upscaler-x2-1.1` | 43 GB |

## Results

Atlas, 2026-12-19: RTX 3090 24 GB (driver 580.196.11), 31 GiB RAM, ComfyUI 0.49.3, frontend 1.61.21, templates
0.11.142, PyTorch 2.11.0+cu130, `VRAM=auto`. Same prompt for every profile (`CINEMATIC_PROMPT` in `bench.py`).

| Profile | Output | Cold | Warm | Peak VRAM | Peak host RAM |
|---|---|---|---|---|---|
| `wan22-14b-t2v-lightning` | 640x640, 81 frames, 16 fps | 114 s | 111 s | 22.7 GiB | 5.4 GiB |
| `wan22-14b-t2v-lightning-720p` | 1280x720, 81 frames, 16 fps | 398 s | 398 s | 19.7 GiB | 14.9 GiB |
| `wan22-14b-t2v` (template defaults) | 640x640, 81 frames, 16 fps | 1014 s | 1016 s | 20.4 GiB | 14.9 GiB |
| `ltx23-t2v` (template defaults) | 1280x704, 121 frames, 25 fps, with audio | 110 s | 52 s | 23.5 GiB | 11.1 GiB |

- Both 14B Wan 2.2 experts and the 22B LTX-2.3 run on the 24 GB card because ComfyUI streams weights between host and
  GPU memory ("dynamic VRAM"); with `VRAM=high` Wan 2.2 14B ran out of GPU memory. Peak VRAM is the whole GPU and
  reaches the card's limit on purpose: ComfyUI fills what is free.
- Cold and warm Wan runs match: the model files stayed in the page cache, so cold means "unloaded from VRAM", not
  "read from disk". The LTX warm run skips the Gemma prompt enhancement (about 30 s), which ComfyUI caches because
  the prompt did not change; only the seed did.
- Swap in use peaked at 3.3 GiB host-wide during the 20-step Wan run (0.4 GiB before the first run).
- For reference, the Wan template quotes an RTX 4090D at 513-536 s (20 steps) and 71-108 s (4-step LoRA) for the
  same 640x640 output.

All runs: `python3 bench.py --report`; full records in `results/`.
