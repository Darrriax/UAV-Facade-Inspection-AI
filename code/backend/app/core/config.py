"""Environment-driven application configuration (12-factor).

Every value is overridable through environment variables or a local ``.env``
file. ``docker-compose.yml`` injects the container-oriented values, so the
defaults here are meant for running the app directly on a developer machine.
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Annotated

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env",),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ------------------------------------------------------------------ app
    PROJECT_NAME: str = "Automated Building Facade Inspection System"
    API_V1_PREFIX: str = "/api/v1"
    ENVIRONMENT: str = "development"
    DEBUG: bool = False
    # Comma-separated list or JSON array; the Vue dev server is allowed by
    # default. NoDecode stops pydantic-settings from JSON-parsing the raw env
    # value, so the validator below can accept `a,b` as well.
    BACKEND_CORS_ORIGINS: Annotated[list[str], NoDecode] = [
        "http://localhost:5173",
        "http://localhost:3000",
    ]

    # ----------------------------------------------------------- PostgreSQL
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str = "facade"
    POSTGRES_PASSWORD: str = "facade"
    POSTGRES_DB: str = "facade"
    # Escape hatch: a complete DSN, e.g. postgresql+psycopg://user:pass@host:5432/db
    DATABASE_URL: str | None = None

    # -------------------------------------------------------- connection pool
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_RECYCLE_SECONDS: int = 1800
    DB_ECHO: bool = False

    # ----------------------------------------------------------- Redis/Celery
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_DB_BROKER: int = 0
    REDIS_DB_RESULT: int = 1
    CELERY_BROKER_URL: str | None = None
    CELERY_RESULT_BACKEND: str | None = None
    # Run tasks inline (useful for tests) instead of dispatching to a worker.
    CELERY_TASK_ALWAYS_EAGER: bool = False
    #: Redis redelivers an unacked task after this many seconds. With
    #: ``task_acks_late`` a long CPU job is still unacked while it runs, so this
    #: must exceed the longest task: a 395-frame 3D build took 7,360 s, well past
    #: Redis' one-hour default. 24 h leaves room above the 4 h NodeODM budget.
    CELERY_VISIBILITY_TIMEOUT_SECONDS: int = 24 * 60 * 60

    # ------------------------------- object storage (Garage, S3-compatible)
    S3_ENDPOINT_URL: str = "http://localhost:3900"
    # Dev-only defaults matching docker-compose.yml. Garage requires the key id
    # to be "GK" followed by 12 hex-encoded bytes.
    S3_ACCESS_KEY_ID: str = "GK0123456789abcdef01234567"
    S3_SECRET_ACCESS_KEY: str = (
        "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    )
    S3_REGION: str = "garage"
    # Endpoint used when *signing* URLs for the browser. Inside compose the API
    # reaches Garage as http://garage:3900, but that hostname means nothing to a
    # browser on the host, so presigned URLs would be quietly unusable. Empty
    # means "same as S3_ENDPOINT_URL".
    S3_PUBLIC_ENDPOINT_URL: str = ""
    S3_USE_SSL: bool = False
    S3_BUCKET_IMAGES: str = "facade-images"
    S3_BUCKET_MODELS: str = "facade-models"
    S3_PRESIGNED_URL_TTL_SECONDS: int = 3600
    # Browser origins allowed to read objects straight from the buckets, applied
    # as the buckets' CORS configuration at startup. This is a storage-side
    # concern and not the same as BACKEND_CORS_ORIGINS: an ``<img>`` tag renders
    # a cross-origin response without CORS at all, but the 3D viewer fetches the
    # ``.glb`` with ``fetch()`` (three.js GLTFLoader), and a cross-origin fetch
    # is only readable when the *bucket* answers with Access-Control-Allow-Origin.
    #
    # ``*`` stays safe because CORS is not what protects these objects: every URL
    # is presigned and short-lived, so an unsigned request is refused with 403
    # whatever its Origin. Narrow this to the deployed origin(s) for production.
    S3_CORS_ALLOWED_ORIGINS: Annotated[list[str], NoDecode] = ["*"]

    # ------------------------------------------------------------- security
    # MUST be replaced in any non-local environment.
    JWT_SECRET_KEY: str = "change-me-in-production"
    JWT_ALGORITHM: str = "HS256"
    # Eight hours: one working session. There is no refresh-token flow, so this
    # TTL *is* the session length - at the former 30 minutes an inspector was
    # signed out mid-way through reviewing masks. (A ``JWT_REFRESH_TOKEN_EXPIRE_DAYS``
    # setting used to sit here too; nothing ever read it, so it was removed rather
    # than left to suggest a refresh flow that does not exist.)
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 480

    # --------------------------------------------------------- AI inference
    # Trained YOLOv9-c segmentation weights (CUBIT-InSeg: crack, spalling).
    # The container's /app is the bind-mounted source tree, so this path is
    # code/backend/model/best.pt on a developer's host.
    YOLO_MODEL_PATH: str = "/app/model/best.pt"
    # "cpu" here, or "cuda" to run on a GPU - the same device string is handed
    # straight to `model.predict(device=...)`, which raises on a device that is
    # not actually present, so CUDA is opted into rather than probed for.
    YOLO_DEVICE: str = "cpu"
    # Inference parameters as validated experimentally by the project author.
    # They are deliberately NOT Ultralytics' defaults (0.25 / 0.5). The
    # confidence threshold was 0.01 until 2026-11-30; on real UAV facade frames
    # that covered whole frames with dozens of tiny false cracks (railings,
    # window and door frames, roof tiles). 0.05 was chosen on eight test frames
    # (four DJI sorties, four UAV2K): it removes most of that noise and keeps
    # the cornice/gable cracks and all four tile-spalling patches of B04_0050.
    # 0.10 is cleaner but loses one of those patches; 0.15+ also drops the B02
    # crack (0.14).
    YOLO_CONFIDENCE_THRESHOLD: float = 0.05
    YOLO_IOU_THRESHOLD: float = 0.7
    YOLO_IMAGE_SIZE: int = 1280
    #: Decode masks back to the *original* frame resolution instead of the
    #: (letterboxed) inference size, so the polygons stored and drawn follow the
    #: real defect boundary rather than the network input scale.
    YOLO_RETINA_MASKS: bool = True
    #: Longest side, in pixels, of the frame the detector is given; larger frames
    #: are downscaled first (0 disables this). Retina masks are decoded at the
    #: frame's own resolution as one uint8 plane per detection, so their memory
    #: grows with pixels x detections: on 8192x6144 (50 MP) DJI frames with
    #: 40-90 detections at conf 0.01 the detection child needed more RAM than the
    #: Docker VM has and was SIGKILLed (`exit -9`), failing whole chunks. 4096 is
    #: the frame size of the earlier sorties the pipeline was run on (4096x3072).
    #: The network input stays `YOLO_IMAGE_SIZE` either way, and masks are stored
    #: normalised, so nothing downstream changes; only polygon detail above the
    #: mask prototypes' own resolution is given up.
    YOLO_MAX_INPUT_SIDE: int = 4096
    #: Upper bound per frame, so one pathological prediction cannot flood the DB.
    YOLO_MAX_DETECTIONS_PER_IMAGE: int = 300
    #: When the weights are missing, emit synthetic defects instead of failing
    #: the batch. Intended for pipeline testing before best.pt is available.
    #: Off by default: a missing or unloadable checkpoint must fail the frames
    #: loudly rather than fill a real project with invented cracks. When it is
    #: switched on, each fabricated frame is flagged (`is_synthetic`) and the UI
    #: shows a "demo mode" banner.
    YOLO_ALLOW_SYNTHETIC_FALLBACK: bool = False

    # ------------------------------------------------------ facade pitch gate
    #: The detector only sees frames shot square to the facade: a frame whose XMP
    #: GimbalPitchDegree (DJI scale: -90 straight down, 0 horizontal) is more than
    #: this many degrees from horizontal is skipped before any network runs. The
    #: inspection method flies two passes - far and tilted for the 3D model, close
    #: (3-5 m) and level for the damage - and the model was trained on the level
    #: kind; tilted frames gave mostly false detections. Skipped frames still go to
    #: the photogrammetry and can be annotated by hand. One value for every
    #: project, on purpose. Frames without the tag are not skipped (see
    #: `app.services.camera_pitch`).
    FACADE_PITCH_TOLERANCE_DEG: float = 10.0

    # ------------------------------------------------ photogrammetry (NodeODM)
    NODEODM_ENABLED: bool = True
    NODEODM_HOST: str = "nodeodm"
    NODEODM_PORT: int = 3000
    #: Per-HTTP-request timeout; image uploads are several MB each.
    NODEODM_REQUEST_TIMEOUT_SECONDS: int = 120
    #: Overall reconstruction budget. The reduced profile below is minutes on a
    #: few dozen frames, but a larger set can run far longer.
    NODEODM_TASK_TIMEOUT_SECONDS: int = 14400
    #: Photogrammetry needs overlapping frames; below this a reconstruction is
    #: doomed, so the step is skipped rather than burning an hour to fail.
    NODEODM_MIN_IMAGES: int = 3
    # Fast/low-memory profile. NodeODM is memory-hungry: full-quality dense
    # reconstruction on a GPU-less host will exhaust RAM long before it finishes.
    #
    # `medium` and not the cheapest tier, measured on a 3-frame facade set:
    # `lowest` extracted ~150 SIFT features per frame and matched 0 pairs, `low`
    # also aborted with "could not process this dataset", and `medium`
    # reconstructed it in well under a minute. Cheaper settings therefore do not
    # save time - they make the 3D step a silent no-op. Raise this for
    # photogrammetry-grade output; lower it only for datasets with generous
    # overlap, and after checking a reconstruction actually completes.
    NODEODM_FEATURE_QUALITY: str = "medium"
    NODEODM_PC_QUALITY: str = "lowest"
    NODEODM_MESH_SIZE: int = 50_000
    #: Longest side, in pixels, of the frames handed to NodeODM; larger frames are
    #: sent as downscaled copies with their EXIF/XMP kept (0 sends originals).
    #: A 91-frame sortie of 8192x6144 (50 MP) DJI frames ran the Docker VM out of
    #: memory: the kernel killed the worker mid-reconstruction, the redelivered
    #: task started a second ODM run beside the first, and that run failed. 4096
    #: is the frame size of the earlier sortie that reconstructed (4096x3072).
    #: The stored frames are untouched, and the solved cameras are kept in
    #: normalised units, so the 2D->3D mapping is unaffected.
    NODEODM_MAX_IMAGE_SIDE: int = 4096
    # Only the 3D asset is wanted, so the orthophoto and the PDF report are
    # skipped - they are pure extra work for this pipeline.
    #
    # Deliberately NOT the `fast-orthophoto` option that would seem to express
    # the same intent: ODM implements it by setting `skip_3dmodel = True`
    # ("Fast orthophoto is turned on, automatically setting --skip-3dmodel"),
    # so enabling it would guarantee that no textured mesh is ever produced.
    NODEODM_SKIP_ORTHOPHOTO: bool = True
    NODEODM_SKIP_REPORT: bool = True
    #: Convert the textured OBJ (+ .mtl + texture images) into a single
    #: self-contained .glb before upload. When the conversion is unavailable the
    #: OBJ and its sidecars are uploaded instead - a completed reconstruction is
    #: never thrown away because of a converter problem (see PhotogrammetryService).
    NODEODM_EXPORT_GLB: bool = True
    #: NodeODM asset name for the textured mesh inside the downloaded output.
    NODEODM_MESH_FILENAME: str = "odm_textured_model_geo.obj"

    # ------------------------------------------- 3D mesh trimming (worker)
    # ODM reconstructs the whole site, not just the building: the road, the lawn
    # and the neighbour's fence all come back as part of the same mesh, and the
    # viewer then spends most of its pixels on them. The worker cuts the mesh
    # down to the building geometrically before storing it (see
    # `app/services/mesh_trim.py`), keeping the coordinates untouched so the
    # projected defects keep landing where they were projected.
    #:
    #: Off by default: the reconstruction is stored exactly as ODM produced it.
    #: Turn it on for a site whose surroundings dominate the model, and check the
    #: result with `python -m app.cli trim-models --dry-run` first.
    MESH_TRIM_ENABLED: bool = False
    #: Share of the lowest vertices the terrain plane is fitted through.
    MESH_TRIM_TERRAIN_PERCENTILE: float = 20.0
    #: Faces this close to the terrain are the ground itself.
    MESH_TRIM_GROUND_CLEARANCE_M: float = 0.3
    #: Height above the terrain that only walls and roofs reach - what the
    #: building is recognised by. Two metres clears kerbs, cars and low walls.
    MESH_TRIM_WALL_HEIGHT_M: float = 2.0
    #: Room kept around the building's footprint, in metres.
    MESH_TRIM_FOOTPRINT_MARGIN_M: float = 2.0
    #: Clusters of standing geometry smaller than this share of the biggest one
    #: are the site (trees, fences, the next building). `0` keeps them all.
    MESH_TRIM_MIN_REGION_SHARE: float = 0.25
    #: Optional roof cut measured from the terrain; `None` keeps everything above
    #: the building (poles, cranes, masts).
    MESH_TRIM_ROOF_HEIGHT_M: float | None = None
    #: Refuse a cut that keeps less than this share of the faces: a result that
    #: small means the thresholds suit another site, and a finished
    #: reconstruction is worth more than a clean one.
    MESH_TRIM_MIN_KEEP_RATIO: float = 0.1
    #: Keep ODM's untouched GLB next to the trimmed one (`<name>.original.glb`),
    #: so a cut that turned out too aggressive can be redone without a rebuild.
    MESH_TRIM_KEEP_ORIGINAL: bool = True

    # ------------------------------------------------- pipeline recovery
    #: A run claims a frame by flipping it to `processing`, and a worker that
    #: dies mid-run (the OOM killer, a `docker compose restart`, a hard stop)
    #: cannot hand its claim back - the row stays `processing` with nobody
    #: working on it. Age is the only evidence available, so a frame claimed
    #: longer ago than this is treated as orphaned and requeued when the project
    #: is started again.
    #:
    #: Deliberately far longer than any legitimate claim: a frame sits in
    #: `processing` for its download plus its inference, and a whole batch is
    #: claimed up front, so the last frame of a large sortie can wait minutes
    #: after the first. Reclaiming a frame that is genuinely being analysed would
    #: have two runs store results for it.
    PROCESSING_STALE_AFTER_SECONDS: int = 30 * 60
    #: A 3D build with no sign of life for this long is treated as failed, and a
    #: new one may be started. The worker writes a heartbeat at least once a
    #: minute while NodeODM runs, so silence this long means the worker died
    #: (or the task was lost) rather than that ODM is slow. Generous on purpose:
    #: handing hundreds of frames to NodeODM and fetching the finished mesh both
    #: run without progress callbacks, and they can take several minutes.
    MODEL3D_STALE_AFTER_SECONDS: int = 30 * 60

    # ------------------------------------------------------------ bulk upload
    # Bounds on a single multipart upload request. A UAV sortie produces
    # hundreds of high-resolution frames, so the limits are generous but finite:
    # an unbounded request is a cheap denial-of-service.
    UPLOAD_MAX_FILES_PER_REQUEST: int = 100
    #: Full-resolution DJI frames (e.g. Mavic 3 Enterprise, Matrice 30/300
    #: payloads) are routinely 25-30 MB and larger, so the old 25 MiB cap
    #: rejected real sorties. 200 MiB lets any single still through while still
    #: bounding one part of a multipart request.
    UPLOAD_MAX_FILE_BYTES: int = 200 * 1024 * 1024  # 200 MiB
    #: A profile photo is drawn at 256 px at most; a drone frame's 200 MiB budget
    #: would only let a phone's full-size original through for nothing.
    AVATAR_MAX_FILE_BYTES: int = 5 * 1024 * 1024  # 5 MiB

    # ------------------------------------------------------------ validators
    @field_validator("BACKEND_CORS_ORIGINS", "S3_CORS_ALLOWED_ORIGINS", mode="before")
    @classmethod
    def _split_origin_list(cls, value: object) -> object:
        """Accept ``a,b`` as well as a JSON array from the environment."""
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith("["):
                return json.loads(stripped)
            return [origin.strip() for origin in stripped.split(",") if origin.strip()]
        return value

    # ------------------------------------------------------------ computed
    @property
    def database_url(self) -> str:
        """Resolved SQLAlchemy DSN (explicit ``DATABASE_URL`` wins)."""
        if self.DATABASE_URL:
            return self.DATABASE_URL
        # URL.create escapes user/password correctly, unlike string interpolation.
        return URL.create(
            drivername="postgresql+psycopg",
            username=self.POSTGRES_USER,
            password=self.POSTGRES_PASSWORD,
            host=self.POSTGRES_HOST,
            port=self.POSTGRES_PORT,
            database=self.POSTGRES_DB,
        ).render_as_string(hide_password=False)

    @property
    def celery_broker_url(self) -> str:
        return self.CELERY_BROKER_URL or (
            f"redis://{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB_BROKER}"
        )

    @property
    def celery_result_backend(self) -> str:
        return self.CELERY_RESULT_BACKEND or (
            f"redis://{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB_RESULT}"
        )

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT.lower() in {"production", "prod"}


@lru_cache
def get_settings() -> Settings:
    """Cached settings accessor (also usable as a FastAPI dependency)."""
    return Settings()


settings = get_settings()
