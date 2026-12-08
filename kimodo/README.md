# Kimodo service

`docker compose up -d kimodo` builds the image from the `Containerfile` (pinned upstream Kimodo plus `patch/service.py` and `patch/contract.py` baked in) and starts a FastAPI service on GPU 0. It loads the model once (about 30 s) and then handles one generation at a time. Only the Hugging Face cache is mounted (`HF_HOME`, default `/opt/huggingface_cache`), and `HF_TOKEN` can be set in `.env`. After changing anything in `patch/`, run `docker compose build kimodo`.

The API listens on port 9000, for example at `http://100.83.6.8:9000` over Tailscale. `GET /health` returns status and model info. `POST /generate` takes `{"prompt", "seed"?, "num_frames"?, "steps"?}` and returns the clip as NPZ bytes (format in `contract.py`):
`curl -X POST http://100.83.6.8:9000/generate -H 'Content-Type: application/json' -d '{"prompt":"a person walks forward","seed":1}' -o clip.npz`.
The port is published on all host interfaces. To restrict it to Tailscale, change the mapping in `compose.yaml` to `100.83.6.8:9000:9000/tcp`.