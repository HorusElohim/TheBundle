# SPDX-FileCopyrightText: 2025-2026 HorusElohim
#
# SPDX-License-Identifier: GPL-3.0-only

# Reproducible ComfyUI for NVIDIA GPUs: every input is pinned and overridable at build time.
ARG PYTHON_IMAGE=python:3.12.16-slim-bookworm

FROM ${PYTHON_IMAGE} AS builder

ARG COMFYUI_VERSION=v0.49.3
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cu130
ARG TORCH_VERSION=2.11.0
ARG TORCHVISION_VERSION=0.26.0
ARG TORCHAUDIO_VERSION=2.11.0

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 --branch "${COMFYUI_VERSION}" https://github.com/comfyanonymous/ComfyUI /opt/ComfyUI \
    && rm -rf /opt/ComfyUI/.git

# Torch first, from the CUDA index: ComfyUI's unpinned `torch` requirement is then already satisfied
# and pip never downloads a second, generic build.
RUN python3 -m venv /opt/ComfyUI.venv \
    && /opt/ComfyUI.venv/bin/pip install --no-cache-dir --quiet --index-url "${TORCH_INDEX_URL}" \
        "torch==${TORCH_VERSION}" "torchvision==${TORCHVISION_VERSION}" "torchaudio==${TORCHAUDIO_VERSION}" \
    && /opt/ComfyUI.venv/bin/pip install --no-cache-dir --quiet -r /opt/ComfyUI/requirements.txt

FROM ${PYTHON_IMAGE} AS nvidia

# The runtime user matches the host owner of the bind-mounted data, so files stay writable on both sides.
ARG UID=1000
ARG GID=1000
ARG COMFYUI_VERSION=v0.49.3

ENV COMFYUI_VERSION=${COMFYUI_VERSION} \
    HOME=/opt/content/cache/home \
    XDG_CACHE_HOME=/opt/content/cache

RUN apt-get update && apt-get install -y --no-install-recommends git ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid "${GID}" comfy \
    && useradd --uid "${UID}" --gid "${GID}" --no-create-home --shell /usr/sbin/nologin comfy \
    && mkdir -p /opt/content /tmp/comfyui \
    && chown comfy:comfy /opt/content /tmp/comfyui

COPY --chown=comfy:comfy --from=builder /opt/ComfyUI /opt/ComfyUI
COPY --chown=comfy:comfy --from=builder /opt/ComfyUI.venv /opt/ComfyUI.venv
COPY --chmod=0755 entrypoint.sh healthcheck.py /usr/local/bin/
COPY --chmod=0755 bootstrap/install_nodes_once.sh /opt/bootstrap/install_nodes_once.sh

USER comfy
WORKDIR /opt/ComfyUI
EXPOSE 8188
STOPSIGNAL SIGINT
# Healthy once the HTTP API answers; the first start takes minutes when custom nodes are opted in.
HEALTHCHECK --interval=15s --timeout=5s --start-period=180s --retries=4 \
    CMD ["/opt/ComfyUI.venv/bin/python", "/usr/local/bin/healthcheck.py"]
ENTRYPOINT ["/bin/bash", "/usr/local/bin/entrypoint.sh"]
