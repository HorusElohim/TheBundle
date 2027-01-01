#!/usr/bin/env bash
# Opt-in custom nodes (INSTALL_CUSTOM_NODES=1): clone once, update on request, install their
# Python dependencies. Any failure fails the start; the marker is written only after a full success.
set -euo pipefail

CN_DIR="${COMFY_BASE_DIR:-/opt/content}/custom_nodes"
MARKER_FILE="${CN_DIR}/.thebundle_custom_nodes_initialized"
PYTHON_BIN="${PYTHON_BIN:-/opt/ComfyUI.venv/bin/python}"
UPDATE_REPOS="${CUSTOM_NODES_UPDATE:-0}"
INSTALL_DEPS="${CUSTOM_NODES_INSTALL_DEPS:-1}"

NODES=(
    "comfyui-manager https://github.com/ltdrdata/ComfyUI-Manager.git"
    "ComfyUI-VideoHelperSuite https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git"
    "ComfyUI-AnimateDiff-Evolved https://github.com/Kosinkadink/ComfyUI-AnimateDiff-Evolved.git"
    "ComfyUI-CogVideoXWrapper https://github.com/kijai/ComfyUI-CogVideoXWrapper.git"
    "ComfyUI-LTXVideo https://github.com/Lightricks/ComfyUI-LTXVideo.git"
    "ComfyUI-WanVideoWrapper https://github.com/kijai/ComfyUI-WanVideoWrapper.git"
)

mkdir -p "${CN_DIR}"
changed=0
for node in "${NODES[@]}"; do
    read -r name repo <<<"${node}"
    target="${CN_DIR}/${name}"
    if [ ! -d "${target}/.git" ]; then
        echo "Installing custom node ${name}"
        git clone --depth 1 "${repo}" "${target}"
        changed=1
    elif [ "${UPDATE_REPOS}" = "1" ]; then
        echo "Updating custom node ${name}"
        git -C "${target}" pull --ff-only
        changed=1
    fi
done

if [ "${INSTALL_DEPS}" = "1" ] && { [ ! -f "${MARKER_FILE}" ] || [ "${changed}" = "1" ]; }; then
    for requirements in "${CN_DIR}"/*/requirements.txt; do
        if [ -f "${requirements}" ]; then "${PYTHON_BIN}" -m pip install --no-cache-dir -r "${requirements}"; fi
    done
    for installer in "${CN_DIR}"/*/install.py; do
        if [ -f "${installer}" ]; then "${PYTHON_BIN}" "${installer}"; fi
    done
    date -u +"%Y-%m-%dT%H:%M:%SZ" >"${MARKER_FILE}"
fi
