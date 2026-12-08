"""Kimodo generation service, baked into the image at build time (see Containerfile).

    POST /generate   {"prompt", "seed", "num_frames", "steps", "model", "first_frame"?}
                     -> the clip as NPZ bytes (kimodo_contract.py), headers
                        X-Generation-Seconds, X-Queue-Seconds, X-Seed, X-Cache
    GET  /health     -> {"model", "loaded", "busy", ...}

Listens on 0.0.0.0:9000 inside the container. What is reachable from outside is decided
only by the published port in compose.yaml.
"""

from __future__ import annotations

import asyncio
import os
import random
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime
from importlib.metadata import version

import numpy as np
import torch
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

import contract  # same file the Windows client uses

PORT = 9000
MODEL_NAME = os.environ.get("KIMODO_MODEL", contract.DEFAULT_MODEL)
CACHE_SIZE = 32


# Module level (not inside a function): with postponed annotations FastAPI resolves the
# endpoint's `body: GenerateBody` against module globals.
class GenerateBody(BaseModel):
    prompt: str = Field(min_length=1, max_length=1000)
    seed: int | None = None
    num_frames: int = Field(
        default=round(contract.DEFAULT_SECONDS * contract.KIMODO_FPS),
        ge=1,
        le=round(contract.MAX_SECONDS * contract.KIMODO_FPS),
    )
    steps: int = Field(default=contract.DEFAULT_STEPS, ge=1, le=1000)
    model: str = contract.DEFAULT_MODEL
    first_frame: list | None = None  # reserved for chaining; not implemented


state = {
    "model": None,
    "skeleton": None,
    "device": None,
    "kimodo_version": "unknown",
    "lock": None,
    "started": time.time(),
}
results: OrderedDict[str, bytes] = OrderedDict()


def _np(x):
    """Kimodo returns torch tensors; convert to numpy and drop the batch dim."""
    if hasattr(x, "detach"):
        x = x.detach().float().cpu().numpy()
    x = np.asarray(x)
    return x[0] if x.ndim >= 1 and x.shape[0] == 1 else x


def load() -> None:
    from kimodo.model.load_model import load_model

    try:
        state["kimodo_version"] = version("kimodo")
    except Exception:
        pass
    state["device"] = "cuda" if torch.cuda.is_available() else "cpu"
    if state["device"] == "cpu":
        print("WARNING: no CUDA device - generation will be very slow")
    t0 = time.time()
    print(f"Loading {MODEL_NAME} on {state['device']} ...")
    model = load_model(MODEL_NAME, device=state["device"])
    model.eval()
    state["model"] = model
    state["skeleton"] = model.output_skeleton
    print(
        f"Model loaded in {time.time() - t0:.1f} s (kimodo {state['kimodo_version']})"
    )


def generate(req: contract.GenerationRequest) -> tuple[bytes, float]:
    """Only called with the lock held, from a worker thread."""
    model = state["model"]
    random.seed(req.seed)
    np.random.seed(req.seed % (2**32))
    torch.manual_seed(req.seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(req.seed)

    t0 = time.time()
    with torch.no_grad():
        out = model(
            prompts=[req.prompt],
            num_frames=req.num_frames,
            num_denoising_steps=req.steps,
            post_processing=True,
        )  # foot-skate cleanup, stays on
    if torch.cuda.is_available():
        torch.cuda.synchronize()
    gen_s = time.time() - t0

    clip = contract.KimodoClip(
        global_rot_mats=_np(out["global_rot_mats"]),
        root_positions=_np(out["root_positions"]),
        posed_joints=_np(out["posed_joints"]),
        foot_contacts=_np(out["foot_contacts"]),
        fps=float(getattr(model, "fps", contract.KIMODO_FPS)),
        bone_order_names=list(state["skeleton"].bone_order_names),
        meta={
            **req.to_json(),
            "generation_s": round(gen_s, 3),
            "kimodo_version": state["kimodo_version"],
            "created": datetime.now().isoformat(timespec="seconds"),
        },
    )
    data = contract.pack(clip)
    contract.unpack(data)  # never send what the client would refuse
    return data, gen_s


@asynccontextmanager
async def lifespan(_app):
    state["lock"] = asyncio.Lock()
    load()  # before the socket accepts anything: no half-loaded requests
    yield


app = FastAPI(
    title="Kimodo service", version=str(contract.CONTRACT_VERSION), lifespan=lifespan
)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "model": MODEL_NAME,
        "loaded": state["model"] is not None,
        "busy": state["lock"].locked(),
        "device": state["device"],
        "kimodo_version": state["kimodo_version"],
        "contract_version": contract.CONTRACT_VERSION,
        "fps": contract.KIMODO_FPS,
        "defaults": {
            "steps": contract.DEFAULT_STEPS,
            "seconds": contract.DEFAULT_SECONDS,
        },
        "uptime_s": round(time.time() - state["started"], 1),
    }


@app.post("/generate")
async def generate_endpoint(body: GenerateBody):
    if body.first_frame is not None:
        raise HTTPException(
            501, "first_frame (chaining) is reserved and not implemented in v1"
        )
    if body.model != MODEL_NAME:
        raise HTTPException(
            409, f"this service runs {MODEL_NAME}, request asked for {body.model}"
        )
    seed = body.seed if body.seed is not None else random.randrange(2**31)
    req = contract.GenerationRequest(
        prompt=contract.GenerationRequest.normalize_prompt(body.prompt),
        seed=seed,
        num_frames=body.num_frames,
        steps=body.steps,
        model=body.model,
    )
    key = req.cache_key()
    print(
        f"[request] {req.prompt!r} seed={seed} frames={req.num_frames} steps={req.steps}"
    )

    t_wait = time.time()
    async with state["lock"]:
        queue_s = time.time() - t_wait
        if key in results:
            # A client retry of an earlier identical request that timed out gets that result
            # instead of a second generation.
            results.move_to_end(key)
            data, gen_s, cache = results[key], 0.0, "hit"
        else:
            try:
                data, gen_s = await asyncio.to_thread(generate, req)
            except Exception as e:
                print(f"[failure] {type(e).__name__}: {e}")
                raise HTTPException(
                    500, f"generation failed: {type(e).__name__}: {e}"[:300]
                ) from None
            results[key] = data
            while len(results) > CACHE_SIZE:
                results.popitem(last=False)
            cache = "miss"

    print(
        f"[done] seed={seed} queue_s={queue_s:.3f} generation_s={gen_s:.3f} bytes={len(data)} cache={cache}"
    )
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={
            "X-Generation-Seconds": f"{gen_s:.3f}",
            "X-Queue-Seconds": f"{queue_s:.3f}",
            "X-Seed": str(seed),
            "X-Cache": cache,
        },
    )


if __name__ == "__main__":
    print(f"Kimodo service on http://0.0.0.0:{PORT}")
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info")
