# Running the system

The whole system (frontend, API, inference worker, PostgreSQL, Redis, Garage S3, NodeODM) runs in Docker from one command. The only thing needed on the host is Docker with Compose v2 (`docker compose version`). Give Docker at least 8 GB of RAM: NodeODM needs several GB during reconstruction.

## 1. Quick start

```bash
docker compose up -d --build     # from the repository root
docker compose ps                # services should become (healthy)
```

The first build takes several minutes: the worker image contains torch and ultralytics (~2 GB).

| Service     | Role                                            | Address                           |
| ----------- | ----------------------------------------------- | --------------------------------- |
| `frontend`  | Vue SPA (Vite dev server, hot reload)           | http://localhost:5173             |
| `api`       | FastAPI                                         | http://localhost:8000/docs        |
| `worker`    | Celery: YOLO detection, then 3D reconstruction  | no port, `docker compose logs -f worker` |
| `postgres`  | database                                        | `localhost:5433`                  |
| `redis`     | Celery broker                                   | `localhost:6379`                  |
| `garage`    | S3 storage for frames and `.glb` models         | http://localhost:3900             |
| `nodeodm`   | OpenDroneMap photogrammetry                     | http://localhost:3000/info        |
| `bootstrap` | one-shot: migrations, buckets, seed accounts    | exits with 0                      |

### What `up` does

1. Starts PostgreSQL, Redis, Garage and NodeODM and waits for their healthchecks.
2. Runs the one-shot `bootstrap` container (`docker/backend/bootstrap.sh`):
   - `alembic upgrade head` (migrations are applied only here);
   - `python -m app.cli init-storage` (creates the buckets and CORS rules);
   - creates the two seed accounts (`create-user --if-exists skip`).
3. Starts `api`, `worker` and `frontend` only after `bootstrap` has finished successfully. If a migration fails, read `docker compose logs bootstrap`.

Everything in `bootstrap` is idempotent, so running `up` again is safe.

### Seed accounts (development only)

| Email                   | Password             | Role      |
| ----------------------- | -------------------- | --------- |
| `admin@example.com`     | `admin-secret-1`     | Admin     |
| `inspector@example.com` | `inspector-secret-1` | Inspector |

They come from `BOOTSTRAP_*` variables. The first Admin cannot be created through the API (it needs an Admin), so it is seeded. Change the passwords in `.env` before the first `up`. More accounts:

```bash
docker compose exec api python -m app.cli create-user --email someone@example.com --role inspector
```

## 2. YOLO weights

The worker loads `YOLO_MODEL_PATH` (default `/app/model/best.pt`). `./code/backend` is mounted to `/app`, so the file is `code/backend/model/best.pt` on the host:

```bash
mkdir -p code/backend/model
cp best.pt code/backend/model/best.pt
docker compose restart worker    # the model is cached per process
```

Without the file frames get status **failed** ("model unavailable"). For UI development only, set `YOLO_ALLOW_SYNTHETIC_FALLBACK=true` in `.env`: the worker then creates fake defects (`inspection_images.is_synthetic`, red "demo mode" banner in the UI). They must not be used to measure accuracy.

### Model parameters

The model is a YOLOv9-c segmentation checkpoint (classes `crack`, `spalling`) trained on the CUBIT-InSeg dataset. It was saved with a patched ultralytics, so `app/services/legacy_yolov9.py` registers the missing blocks before loading, and `dill` is needed for unpickling (already in the worker image).

Inference parameters are tuned for this checkpoint (`code/backend/app/core/config.py`):

| Variable                    | Value  | Note                                              |
| --------------------------- | ------ | ------------------------------------------------- |
| `YOLO_IMAGE_SIZE`           | 1280   |                                                   |
| `YOLO_CONFIDENCE_THRESHOLD` | 0.05   | was 0.01 until 2026-11-30 (too many false cracks) |
| `YOLO_IOU_THRESHOLD`        | 0.7    |                                                   |
| `YOLO_RETINA_MASKS`         | true   | masks at the original frame size                  |

They differ from the ultralytics defaults (0.25 / 0.5) on purpose; changing them changes the detection results.

## 3. Configuration

A `.env` file is optional: every variable has a default for development. To change something:

```bash
cp code/backend/.env.example .env
```

Main variables:

- `POSTGRES_PORT` – published port of PostgreSQL, **5433** by default (5432 is often taken by a local PostgreSQL). `API_PORT`, `REDIS_PORT`, `GARAGE_PORT`, `NODEODM_PORT` and `FRONTEND_PORT` change the other ports.
- `JWT_SECRET_KEY` – read by both `api` and `worker`. After changing it run `docker compose up -d`.
- `S3_PUBLIC_ENDPOINT_URL` – address inside presigned URLs, must be reachable from the browser (`http://localhost:3900`). Containers use `http://garage:3900` internally, so do not put `localhost` into the internal endpoint.
- `VITE_WATCH_POLLING` – `true` by default (needed on Docker Desktop); set `false` on Linux.
- `NODEODM_MIN_IMAGES` (default 3), `NODEODM_FEATURE_QUALITY` (default `medium`) – 3D reconstruction settings.
- `BOOTSTRAP_ADMIN_*`, `BOOTSTRAP_INSPECTOR_*` – seed accounts. An empty `*_EMAIL` skips that account.

## 4. Database migrations

Migrations are applied automatically by `bootstrap`. Creating a new one:

```bash
docker compose exec api alembic revision --autogenerate -m "add something"
docker compose exec api alembic upgrade head     # or: docker compose up -d
docker compose exec api alembic current
```

Check the generated migration before applying it.

## 5. Frontend on the host (optional)

By default the frontend runs in Docker. To use local Node (e.g. for Vue Devtools), stop the container first because both use port 5173:

```bash
docker compose stop frontend
cd code/frontend && npm install && npm run dev
```

The dev server proxies `/api` to `http://localhost:8000`. Set `VITE_API_BASE_URL` in `code/frontend/.env.local` only if the API is on another origin. On macOS use `localhost`, not `127.0.0.1`. Before finishing a change:

```bash
docker compose exec frontend npm run typecheck   # vue-tsc
docker compose exec frontend npm run build       # typecheck + production build
```

After changing `package.json` run `docker compose exec frontend npm install` (the container has its own `node_modules` volume).

## 6. Useful commands

```bash
docker compose logs -f api worker        # logs of API and worker
docker compose logs -f frontend          # Vite logs
docker compose restart api               # if --reload missed a change
docker compose stop worker               # frames stay `pending` (to test the progress UI)
docker compose up -d --scale worker=3    # more workers
docker compose down                      # stop, data is kept
docker compose down -v                   # stop and delete DB, buckets and ODM data
```

## 7. Troubleshooting

| Problem | Cause / fix |
| ------- | ----------- |
| `address already in use` on startup | A port is taken. Set the matching variable (`POSTGRES_PORT`, `FRONTEND_PORT`, ...) in `.env` and run `up` again. Frontend uses `--strictPort`, so it fails instead of moving to another port. |
| `/api/...` returns 404 or HTML | API is down or the proxy target is wrong: `docker compose ps api`, `docker compose logs api`, check `VITE_API_PROXY_TARGET`. There is no `/health` route, use `/docs`. |
| `api` or `worker` does not start | `bootstrap` failed: `docker compose logs bootstrap`, fix the cause, `docker compose up -d`. |
| Frames stay `Pending` | The worker does not consume the queue: `docker compose logs worker`. If the upload returned `task_id: null`, Redis was unreachable during upload (see API log). |
| `SYNTHETIC defects` in worker log | No weights at `code/backend/model/best.pt` (see section 2). |
| Login fails after changing `.env` | `JWT_SECRET_KEY` differs between containers: `docker compose up -d`. |
| `alembic: can't find revision` | Stale bind mount: `docker compose restart api`. |
| Frontend cannot resolve a new dependency | `docker compose exec frontend npm install` or `docker compose up -d --build frontend`. |
| No hot reload in the browser | Check `VITE_WATCH_POLLING=true` and look for `[vite] hmr update` in `docker compose logs -f frontend`. |
| 3D step never finishes | NodeODM is slow (tens of minutes for a real flight) and needs at least `NODEODM_MIN_IMAGES` overlapping frames. Progress: `docker compose logs -f worker` and http://localhost:3000/info. 2D results do not depend on it. |
| 3D fails with `could not process this dataset` | Too few matched features. Use more frames with better overlap or raise `NODEODM_FEATURE_QUALITY` (on a 3-frame set `lowest` and `low` failed, `medium` worked). Details: `docker compose exec nodeodm sh -c 'tail -40 /var/www/data/<task-uuid>/task_output.txt'` (the uuid is in the worker log). |
| `Only ODM's 2.5D mesh ... is available` | ODM built only a planar mesh, the dataset overlap is insufficient. |
| 3D page shows an error or no model | Read the error on the page and `docker compose logs worker`. Stored models: `docker compose exec postgres psql -U facade -d facade -c 'select s3_path, created_at from models_3d order by created_at desc limit 3'`. |
