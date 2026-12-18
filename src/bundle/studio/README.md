# TheBundle Studio

An independent private control-plane site for a hybrid local/cloud production pipeline. The first release is intentionally read-only. It reports control-node resources, GPU worker telemetry, the local ComfyUI queue and installed diffusion models/checkpoints. It never submits jobs, runs arbitrary browser commands, downloads models or invokes paid providers.

## Run

Install `thebundle[website-core]` from the checkout. Configure the SSH alias of the GPU worker (optional, using your existing trusted SSH configuration):

```sh
export BUNDLE_STUDIO_WORKER_SSH=atlas
bundle website site start studio --host 127.0.0.1 --port 8100
```

Open `http://127.0.0.1:8100/` for the dashboard or `/api/status` for typed JSON telemetry. Refresh manually for current measurements. If the SSH alias is not set, worker telemetry is reported as not configured. If unavailable, the UI never invents GPU or queue statistics. The `Jetson` and `Atlas` labels describe the intended home-lab deployment; local metrics refer to whichever host actually serves Studio.

## Private GPU connection

Start ComfyUI on the GPU worker using a loopback-only listener, then establish a tunnel from the Studio host using the existing authenticated SSH relationship:

```sh
ssh -N -o BatchMode=yes -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=yes \
    -L 127.0.0.1:8188:127.0.0.1:8188 atlas
```

If another local port is required, set `BUNDLE_STUDIO_COMFY_PORT` accordingly. The monitor always connects directly to `127.0.0.1` and never accepts a destination from browser input. It queries only `/prompt`, `/models/diffusion_models`, and `/models/checkpoints` via GET. Existing SSH authentication and verified host keys are required. No credentials are stored by Studio.

The repository also contains `pods/pods/ai/comfyui`. Before using it remotely, review and override its published port (bind it only to `127.0.0.1`), `INSTALL_CUSTOM_NODES=0`, and CUDA/ComfyUI version pins. Do not start Docker or change firewall settings remotely without a separate operator-approved plan. A native isolated installation can use the same Studio interface.

## Remote access

Studio defaults to loopback. On a host with a verified WireGuard connection, bind **only** to the host's WireGuard interface address, using `--host <VPN_ADDRESS> --port 8100`. The Studio CLI rejects wildcard and public addresses. Do not publish this port on the router or mount this site into a publicly exposed reverse proxy. The MVP has no application-level login; the private VPN and host firewall are its security boundary. Restrict access to trusted peers. Keep the existing SSH access as a fallback. Deployment and service persistence are separate operator tasks.

## Next increments

1. Local ComfyUI installation and a reproducible native workflow benchmark.
2. Typed workflow submission, durable job tracking and private asset delivery.
3. Provider adapters and explicit approvals for any paid job.
