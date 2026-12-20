"""Standalone Flask image server for zlamabama (4090).

Runs image_gen.py as a standalone HTTP service. EC2 chat-ui calls this via
the reverse SSH tunnel. Canonical copy: node-scripts/image_server.py in the
pollen repo; deployed at /home/irfan/chat-ui/image_server.py on the 4090
(image-server.service user unit).

Endpoints:
  POST /api/generate-image  {prompt, steps?, width?, height?}
      -> {ok, filename, image_b64, elapsed}
  GET  /api/image-status    -> status info
  GET  /healthz             -> {ok: true}

SDXL holds ~9GB of VRAM once loaded, on the same GPU that serves Petals
blocks 18:32 (13GB) and NCM. Images are rare, so since 2026-12-20 the
pipeline is UNLOADED after IMAGE_IDLE_UNLOAD_S (default 15 min) idle and
lazily reloaded on the next request (~30-60s first-image latency). Before
this, one image request left SDXL resident until a manual restart and
squeezed the Petals tail span toward OOM.
"""

import base64
import gc
import logging
import os
import threading
import time

from flask import Flask, jsonify, request

import image_gen

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")
log = logging.getLogger("image_server")

app = Flask(__name__)

IDLE_UNLOAD_S = int(os.getenv("IMAGE_IDLE_UNLOAD_S", "900"))
_gen_lock = threading.Lock()   # held for the whole generation; unloader skips while busy
_last_used = [time.time()]


def _idle_unloader():
    while True:
        time.sleep(60)
        try:
            if not image_gen.is_ready():
                continue
            if time.time() - _last_used[0] < IDLE_UNLOAD_S:
                continue
            if not _gen_lock.acquire(blocking=False):
                continue  # a generation is running right now
            try:
                with image_gen._pipeline_lock:
                    pipe = image_gen._pipeline
                    image_gen._pipeline = None
                del pipe
                gc.collect()
                try:
                    import torch
                    torch.cuda.empty_cache()
                except Exception:
                    pass
                log.info("Idle %ds: unloaded the image pipeline, VRAM returned "
                         "to the Petals/NCM side (reloads on next request)", IDLE_UNLOAD_S)
            finally:
                _gen_lock.release()
        except Exception:
            log.exception("idle unloader cycle failed (will retry)")


threading.Thread(target=_idle_unloader, daemon=True).start()


@app.route("/healthz")
def healthz():
    return jsonify(ok=True)


@app.route("/api/image-status")
def status():
    return jsonify(
        enabled=image_gen.is_enabled(),
        loading=image_gen.is_loading(),
        ready=image_gen.is_ready(),
        model=image_gen.IMAGE_MODEL,
        device=image_gen.IMAGE_DEVICE,
    )


@app.route("/api/generate-image", methods=["POST"])
def generate():
    if not image_gen.is_enabled():
        return jsonify(ok=False, error="Image generation is disabled"), 503

    body = request.get_json(silent=True) or {}
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        return jsonify(ok=False, error="No prompt provided"), 400
    if len(prompt) > 500:
        return jsonify(ok=False, error="Prompt too long (max 500 chars)"), 400

    steps = body.get("steps")
    width = body.get("width")
    height = body.get("height")

    try:
        with _gen_lock:
            _last_used[0] = time.time()
            result = image_gen.generate_image(
                prompt,
                steps=int(steps) if steps else None,
                width=int(width) if width else None,
                height=int(height) if height else None,
            )
            _last_used[0] = time.time()
        with open(result["path"], "rb") as f:
            image_b64 = base64.b64encode(f.read()).decode("ascii")
        return jsonify(
            ok=True,
            filename=result["filename"],
            image_b64=image_b64,
            elapsed=result["elapsed"],
        )
    except Exception as e:
        log.exception("Image generation failed")
        return jsonify(ok=False, error=str(e)), 500


if __name__ == "__main__":
    port = int(os.getenv("IMAGE_SERVER_PORT", "5001"))
    log.info("Starting image server on 0.0.0.0:%d", port)
    app.run(host="0.0.0.0", port=port, threaded=True)
