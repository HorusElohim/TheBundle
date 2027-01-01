#!/bin/bash
# Start ComfyUI from the persistent /opt/content tree. Custom nodes are installed only when opted in.
set -euo pipefail

MODEL_DIRS=(checkpoints clip clip_vision configs controlnet diffusers diffusion_models embeddings gligen hypernetworks
    latent_upscale_models loras photomaker style_models text_encoders unet upscale_models vae vae_approx)
mkdir -p /opt/content/{models,custom_nodes,input,output,user,cache/home} "${MODEL_DIRS[@]/#//opt/content/models/}"

if [ -z "$(ls -A /opt/content/models/configs/)" ]; then
    cp -r /opt/ComfyUI/models/configs/. /opt/content/models/configs/
fi

if [ "${INSTALL_CUSTOM_NODES:-0}" = "1" ]; then
    # A failed opt-in install stops the container: a half-installed node set must not look healthy.
    /bin/bash /opt/bootstrap/install_nodes_once.sh
fi

STARTUP_ARGS=(--listen "${LISTEN_ADDR:-0.0.0.0}" --max-upload-size "${MAX_UPLOAD_MB:-100}"
    --base-directory /opt/content --temp-directory /tmp/comfyui --disable-auto-launch)

# Cross-origin access lets any web page drive the API from a browser: off unless an origin is named.
if [ -n "${CORS_HEADER:-}" ]; then
    STARTUP_ARGS+=(--enable-cors-header "${CORS_HEADER}")
fi

if [ -f /etc/ssl/private/key.pem ] && [ -f /etc/ssl/private/cert.pem ]; then
    STARTUP_ARGS+=(--tls-keyfile /etc/ssl/private/key.pem --tls-certfile /etc/ssl/private/cert.pem)
fi

if [ "${GPU_ONLY:-false}" = "true" ]; then
    STARTUP_ARGS+=(--gpu-only)
elif [ "${CPU_ONLY:-false}" = "true" ]; then
    STARTUP_ARGS+=(--cpu)
fi

case "$(printf '%s' "${VRAM:-auto}" | tr -d '\r')" in
    auto) ;;
    high) STARTUP_ARGS+=(--highvram) ;;
    normal) STARTUP_ARGS+=(--normalvram) ;;
    low) STARTUP_ARGS+=(--lowvram) ;;
    no) STARTUP_ARGS+=(--novram) ;;
    *) echo "Ignoring VRAM='${VRAM}': expected auto, high, normal, low or no" >&2 ;;
esac

if [ "${SPLIT_CROSS_ATTENTION:-false}" = "true" ]; then
    STARTUP_ARGS+=(--use-split-cross-attention)
fi

echo "Starting ComfyUI ${COMFYUI_VERSION:-} with:"
printf '  %q\n' "${STARTUP_ARGS[@]}"
exec /opt/ComfyUI.venv/bin/python /opt/ComfyUI/main.py "${STARTUP_ARGS[@]}"
