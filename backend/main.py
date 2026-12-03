import asyncio
import base64
import math
import uuid
import os
import re
import random
import time
from typing import Literal, Optional, List
from contextlib import asynccontextmanager

from fastapi import (
    BackgroundTasks,
    FastAPI,
    UploadFile,
    File,
    Form,
    HTTPException,
    Depends,
    Query,
    status,
)
from botocore.exceptions import ClientError
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field
from core.random_query import RandomQueryManager
import secrets
import json
from enum import Enum
import redis.asyncio as redis

# Imports from Core
from core.config import settings
from core.embedding import EmbeddingClient, get_sparse_embedding
from core.storage import (
    STAGING_PREFIX,
    delete_object,
    download_object,
    get_object_size,
    key_from_public_url,
    presign_staging_put,
    upload_file_to_r2,
)
from core.db import QdrantClientWrapper
from core.utils import process_image_for_embedding, save_as_webp
from core.generate_description import description_generator
from core.rewrite_collection import collection_writer
from core.autocomplete import autocomplete_manager
from core import analytics
from core import gallery_collections as gc
from core.taken_at import in_window, parse_day, to_taken_at
from core.watermark import (
    WatermarkUnavailable,
    format_watermark_id,
    new_watermark_id,
    read_photo,
    watermark_photo,
)
from PIL import UnidentifiedImageError

async def _none():
    return None


# --- Initialize Clients ---
embedding_client = EmbeddingClient()
qdrant_wrapper = QdrantClientWrapper()
redis_client = redis.Redis.from_url(
    settings.REDIS_URL,
    decode_responses=True,
)
random_query_manager = RandomQueryManager(redis_client, qdrant_wrapper, embedding_client)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: Initialize Qdrant Collection
    await qdrant_wrapper.init_collection()
    # Images from before `taken_at` existed get theirs (one pass over the payloads)
    try:
        filled = await qdrant_wrapper.backfill_taken_at()
        if filled:
            print(f"Set taken_at on {filled} image(s).")
    except Exception as e:
        print(f"Warning: could not backfill taken_at: {e}")
    # Photos from before addresses existed get theirs
    try:
        filled = await _backfill_photo_slugs()
        if filled:
            print(f"Gave {filled} photo(s) an address.")
    except Exception as e:
        print(f"Warning: could not backfill photo slugs: {e}")
    # Collections from before addresses existed get theirs
    try:
        filled = await _backfill_collection_slugs()
        if filled:
            print(f"Gave {filled} collection(s) an address.")
    except Exception as e:
        print(f"Warning: could not backfill collection slugs: {e}")
    # Load the saved autocomplete model (if any) and refresh it from Qdrant in the background
    autocomplete_manager.start(qdrant_wrapper)
    decay_task = asyncio.create_task(_decay_loop())
    # Fill the random-query queue in the background so the first click is already served from it
    await random_query_manager.warm_up()
    yield
    decay_task.cancel()
    try:
        await decay_task
    except asyncio.CancelledError:
        pass
    await autocomplete_manager.close()
    await random_query_manager.close()
    await redis_client.close()
    await qdrant_wrapper.client.close()


app = FastAPI(title="Gallery RAG Backend", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Bookkeeping the public site has no use for. The watermark id stays with the admin, whose watermark
# check is what turns it back into a photo.
PRIVATE_FIELDS = {
    "collections_opt_out",
    "former_slugs",
    "watermark_id",
    "watermark_model",
    "watermark_verified",
}


def _public_metadata(payload: dict) -> dict:
    """An image's payload minus the bookkeeping the site has no use for."""
    return {k: v for k, v in (payload or {}).items() if k not in PRIVATE_FIELDS}


@app.get("/autocomplete")
async def autocomplete(q: str):
    """
    Get autocomplete suggestions for the given query.
    """
    if not q:
        return {"suggestions": []}

    suggestions = autocomplete_manager.suggest(q)
    return {"suggestions": suggestions}


# --- Photo addresses ---
# A photo's address is its `slug`, made from its title like a collection's (see
# core/gallery_collections.py); a title change gives it a new one and keeps the old ones in
# `former_slugs`, which still lead to it. Picking an address and writing it happen under this
# lock, so two photos with the same title saved at once cannot both get it.
_slug_lock = asyncio.Lock()


async def _photo_slug(title: str, except_id: Optional[str] = None) -> str:
    """An address for a photo with this title that no other photo has or had."""
    base = gc.slugify(title, fallback="photo")
    slug = base
    while gc.is_uuid(slug) or await qdrant_wrapper.slug_taken(slug, except_id):
        slug = gc.with_suffix(base)
    return slug


async def _readdress_photo(image_id: str, payload: dict, title: str) -> dict:
    """Payload keys that give a retitled photo the address of its new title, keeping the old one."""
    slug = await _photo_slug(title, except_id=image_id)
    former = gc.dedupe([*(payload.get("former_slugs") or []), payload.get("slug")])
    return {"slug": slug, "former_slugs": [s for s in former if s != slug]}


async def _find_photo(ref: str):
    """A photo by its id, its address, or an address it had before its title changed."""
    if gc.is_canonical_uuid(ref):
        return await qdrant_wrapper.get_point(ref)
    point = await qdrant_wrapper.find_point_by_slug(ref)
    if point is None and ref != ref.lower():
        point = await qdrant_wrapper.find_point_by_slug(ref.lower())
    return point


async def _backfill_photo_slugs() -> int:
    """Give photos from before addresses existed theirs, in one pass over the payloads."""
    async with _slug_lock:
        points, offset = [], None
        while True:
            page, offset = await qdrant_wrapper.scroll(limit=500, offset=offset)
            points.extend(page)
            if offset is None:
                break
        taken = set()
        for p in points:
            payload = p.payload or {}
            if payload.get("slug"):
                taken.add(payload["slug"])
            taken.update(payload.get("former_slugs") or [])
        updates = {}
        for p in points:
            payload = p.payload or {}
            if payload.get("slug"):
                continue
            slug = gc.unique_slug(gc.slugify(payload.get("title", ""), fallback="photo"), taken)
            taken.add(slug)
            updates[str(p.id)] = {"slug": slug, "former_slugs": payload.get("former_slugs") or []}
        if updates:
            await qdrant_wrapper.set_payloads(updates)
        return len(updates)


@app.get("/image/{ref}")
async def get_image_by_id(ref: str):
    """
    Get a single image by its id or its address (`slug`), or an address it had before
    its title changed. The response carries the current `slug` in `metadata`.
    """
    try:
        point = await _find_photo(ref)
        if not point:
            raise HTTPException(status_code=404, detail="Image not found")

        metadata = point.payload
        return SearchResult(
            preview_url=metadata.get("preview_url", ""),
            original_url=metadata.get("original_url", ""),
            score=1.0,  # Exact match by ID
            metadata=_public_metadata(metadata),
            id=str(point.id),
        )
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        print(f"Error fetching image {ref}: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


# --- Security ---
security = HTTPBasic()


def verify_credentials(credentials: HTTPBasicCredentials = Depends(security)):
    expected_username = os.getenv("ADMIN_USERNAME")
    expected_password = os.getenv("ADMIN_PASSWORD")

    # Without configured credentials there is nothing to authenticate against.
    # Refuse rather than crashing inside compare_digest on a None operand.
    if not expected_username or not expected_password:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Admin credentials are not configured on the server",
        )

    # Compare as bytes so non-ASCII credentials cannot raise, and evaluate both
    # halves before combining so the check stays constant-time.
    is_correct_username = secrets.compare_digest(
        credentials.username.encode("utf-8"), expected_username.encode("utf-8")
    )
    is_correct_password = secrets.compare_digest(
        credentials.password.encode("utf-8"), expected_password.encode("utf-8")
    )

    if not (is_correct_username and is_correct_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


# --- Pydantic Models for Search ---
class SearchMode(str, Enum):
    HYBRID = "hybrid"
    TEXT_ONLY = "text-only"
    IMAGE_ONLY = "image-only"


class SearchRequest(BaseModel):
    query: str
    limit: int = 4
    similarity_threshold: Optional[float] = None
    search_mode: SearchMode = SearchMode.HYBRID


class SimilarToRequest(BaseModel):
    image_url: str
    limit: int = 4


class SearchResult(BaseModel):
    id: str
    preview_url: str
    original_url: str
    metadata: dict
    score: float


class GalleryResponse(BaseModel):
    items: List[SearchResult]
    next_cursor: Optional[str] = None


class FeedRequest(BaseModel):
    limit: int = 20
    seen_ids: List[str] = []
    # "default" is the recommended feed; "newest" and "oldest" go by the time each photo was taken
    order: Literal["default", "newest", "oldest"] = "default"
    # Time orders only: the `next_cursor` of the previous page
    cursor: Optional[str] = None


class GenerateDescriptionResponse(BaseModel):
    title: str
    description: str


# --- Endpoints ---


async def _embed_metadata(
    title: str,
    description: Optional[str],
    taken_time: Optional[str],
    camera: Optional[str],
):
    """
    Builds the metadata text and embeds it for the two text indexes (`sparse` BM25 and
    `dense-text`). Shared by ingest and metadata edits so both always index the same text.
    Returns (metadata_text, sparse_vector, text_dense_vector).
    """
    metadata_text = f"{title} {description or ''} {taken_time or ''} {camera or ''}"

    # FastEmbed is CPU bound, might want to offload if heavy, but for short text it's fast.
    sparse_vec = await run_in_threadpool(get_sparse_embedding, metadata_text)

    try:
        text_dense_embedding = await run_in_threadpool(
            embedding_client.get_embedding,
            text=metadata_text,
            model=settings.TEXT_MODEL,
        )
    except Exception as e:
        print(f"Warning: Metadata Dense Embedding failed: {e}")
        raise HTTPException(
            status_code=500, detail=f"Metadata Embedding failed: {str(e)}"
        )

    return metadata_text, sparse_vec, text_dense_embedding


async def _embed_query(query: str, search_mode: Optional[SearchMode] = None):
    """
    Embeds a search query for the indexes `search_mode` (default hybrid) uses: CLIP for
    `dense-image`, MiniLM for `dense-text`, BM25 for `sparse`. Returns (image, text, sparse);
    a vector the mode does not use is None. Shared by /search and collections, so a collection
    is searched exactly like the site's search box would search its text.
    """
    mode = search_mode or SearchMode.HYBRID
    use_image = mode != SearchMode.TEXT_ONLY
    use_text = mode != SearchMode.IMAGE_ONLY

    async def dense(model: str):
        return await run_in_threadpool(
            embedding_client.get_embedding, text=query, is_query=True, model=model
        )

    # Dense ones are issued together; the service queues them on its single worker.
    image_vec, text_vec = await asyncio.gather(
        dense(settings.CLIP_MODEL) if use_image else _none(),
        dense(settings.TEXT_MODEL) if use_text else _none(),
    )
    sparse_vec = await run_in_threadpool(get_sparse_embedding, query)
    return image_vec, text_vec, sparse_vec


class DuplicateMatch(BaseModel):
    id: str
    title: str
    preview_url: str
    taken_time: Optional[str] = None
    # Cosine of the two images' CLIP vectors
    score: float


# Long edge of the published original (`<uuid>_original.webp`) by default. The watermark's memory use
# grows with this size: the admin can go up to PUBLISH_MAX_SIZE, at the risk of an out-of-memory crash.
ORIGINAL_MAX_SIZE = 3000
PUBLISH_MAX_SIZE = 6000


class PublishSettings(BaseModel):
    """WebP quality and long edge of the published files. Photos are never scaled up."""

    preview_quality: int = Field(5, ge=1, le=100)
    preview_max_size: int = Field(1200, ge=100, le=PUBLISH_MAX_SIZE)
    original_quality: int = Field(90, ge=1, le=100)
    original_max_size: int = Field(ORIGINAL_MAX_SIZE, ge=100, le=PUBLISH_MAX_SIZE)

# One full-size photo in memory at a time. The server is small: a second one on top of an ingest's
# peak can run it out of memory, and the browser no longer spaces these requests out on its own.
_image_work = asyncio.Lock()


def _read_file(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


async def _duplicate_matches(image_vector: List[float]) -> List[DuplicateMatch]:
    """Up to three images in the gallery that look like the same photo, closest first."""
    points = await qdrant_wrapper.nearest_images(
        image_vector, limit=3, min_score=settings.DUPLICATE_THRESHOLD
    )
    return [
        DuplicateMatch(
            id=str(p.id),
            title=(p.payload or {}).get("title") or "Untitled",
            preview_url=(p.payload or {}).get("preview_url", ""),
            taken_time=(p.payload or {}).get("taken_time"),
            score=round(p.score, 4),
        )
        for p in points
    ]


async def _ingest_bytes(
    file_bytes: bytes,
    title: str,
    taken_time: Optional[str],
    camera: Optional[str],
    description: Optional[str],
    collection_ids: Optional[List[str]] = None,
    allow_duplicate: bool = False,
    watermark: bool = False,
    publish: Optional[PublishSettings] = None,
):
    """
    Shared ingest pipeline (see /ingest for the steps). Takes the raw image bytes
    so it works for both multipart uploads and files pulled from the R2 staging area.

    With `watermark`, the photo is scaled to its published size and gets an invisible TrustMark
    watermark carrying a new id before its WebP files are made from it; the id is read back from the
    published original to check it survived, and both go on the record. If the watermark cannot be
    added the ingest fails (503) rather than publishing the photo without it.

    `collection_ids` is the admin's explicit choice of collections ([] = none, and it sticks);
    None lets the server match the new image against the collections' anchors.

    An image that looks like one already in the gallery is refused with 409 and the closest
    matches, before anything is written, unless `allow_duplicate` is set.
    """
    publish = publish or PublishSettings()
    try:
        # 1. CLIP vector of the image. It comes first, so a likely duplicate is caught before
        #    anything is converted or published. The embedding service gets a downscaled JPEG.
        base64_str = await run_in_threadpool(process_image_for_embedding, file_bytes)

        print("Prepare to embed image via embedding service...")

        try:
            dense_embedding = await run_in_threadpool(
                embedding_client.get_embedding, image_base64=base64_str
            )
        except Exception as e:
            print(e)
            raise HTTPException(
                status_code=500, detail=f"Image embedding failed: {str(e)}"
            )

        print(f"Dense embedding length: {len(dense_embedding)}")

        # 2. The same photo may already be in the library under another name. The admin
        #    decides: nothing is written, and the request can be repeated with allow_duplicate.
        if not allow_duplicate:
            matches = await _duplicate_matches(dense_embedding)
            if matches:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "This photo looks like one already in the gallery",
                        "matches": [m.model_dump() for m in matches],
                    },
                )

        # 3. Prepare filenames
        file_uuid = uuid.uuid4()

        # Generate filenames for R2 (WebP)
        # Quality and long edge of each file come from `publish`
        storage_filename_preview = f"{file_uuid}_preview.webp"
        storage_filename_original = f"{file_uuid}_original.webp"

        # Save temp files for R2 upload
        temp_filename_preview = f"/tmp/{storage_filename_preview}"
        temp_filename_original = f"/tmp/{storage_filename_original}"

        # 3.1 Watermark: both WebP files are made from the watermarked photo
        source = file_bytes
        watermark_id = new_watermark_id() if watermark else None
        if watermark_id is not None:
            try:
                source = await run_in_threadpool(
                    watermark_photo, file_bytes, watermark_id, publish.original_max_size
                )
            except WatermarkUnavailable as e:
                raise HTTPException(status_code=503, detail=f"Watermark unavailable: {e}")

        # 3.2 Save Preview with lower resolution
        await run_in_threadpool(
            save_as_webp,
            source,
            temp_filename_preview,
            publish.preview_quality,
            max_size=publish.preview_max_size,
        )

        # 3.3 Save Original
        await run_in_threadpool(
            save_as_webp,
            source,
            temp_filename_original,
            publish.original_quality,
            max_size=publish.original_max_size,
        )
        del source

        # 3.4 The watermark has to survive the WebP compression: read it back from the original.
        #     A photo whose mark does not read still goes up, flagged.
        watermark_verified = False
        if watermark_id is not None:
            try:
                published = await run_in_threadpool(_read_file, temp_filename_original)
                watermark_verified = await run_in_threadpool(read_photo, published) == watermark_id
            except Exception as e:
                print(f"Could not read the watermark back: {e}")
            if not watermark_verified:
                print(f"Warning: the watermark of {file_uuid} does not read back")

        # 4. R2 Upload
        try:
            # Upload the Preview WebP file
            r2_url_preview = await run_in_threadpool(
                upload_file_to_r2, temp_filename_preview, storage_filename_preview
            )
            # Upload the Original WebP file
            r2_url_original = await run_in_threadpool(
                upload_file_to_r2, temp_filename_original, storage_filename_original
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"R2 Upload failed: {str(e)}")
        finally:
            if os.path.exists(temp_filename_preview):
                os.remove(temp_filename_preview)
            if os.path.exists(temp_filename_original):
                os.remove(temp_filename_original)

        print(f"Uploaded to R2. Preview: {r2_url_preview}, Original: {r2_url_original}")

        # 5. Sparse + dense embedding of the metadata text
        metadata_text, sparse_vec, text_dense_embedding = await _embed_metadata(
            title, description, taken_time, camera
        )

        # 6. Collections: the admin's explicit choice, or whatever matches the anchors
        taken_at = to_taken_at(taken_time)
        if collection_ids is None:
            member_ids = await _auto_collections(text_dense_embedding, taken_at)
            membership = gc.membership_payload(member_ids, by_admin=False)
        else:
            membership = gc.membership_payload(collection_ids, by_admin=True)

        # 7. Qdrant Upsert
        point_id = str(file_uuid)
        payload = {
            "title": title,
            "taken_time": taken_time,
            "taken_at": taken_at,
            "camera": camera,
            "description": description,
            "preview_url": r2_url_preview,
            "original_url": r2_url_original,
            "type": "image",
            **membership,
        }
        if watermark_id is not None:
            payload.update(
                watermark_id=format_watermark_id(watermark_id),
                watermark_model=settings.WATERMARK_MODEL_TYPE,
                watermark_verified=watermark_verified,
            )

        async with _slug_lock:
            payload.update(slug=await _photo_slug(title), former_slugs=[])
            await qdrant_wrapper.upsert_point(
                point_id=point_id,
                image_dense_vector=dense_embedding,
                text_dense_vector=text_dense_embedding,
                sparse_vector=sparse_vec,
                payload=payload,
            )

        # 8. Add to Redis Pools for Waterfall Recommendation
        await redis_client.zadd("gallery:pool:active", {point_id: 0})
        await redis_client.zadd("gallery:pool:explore", {point_id: 0})

        # 9. New title/description text: refresh the autocomplete index after a quiet period
        autocomplete_manager.schedule_rebuild()
        if membership["collection_ids"]:
            _invalidate_collections_cache()

        return {
            "status": "success",
            "id": point_id,
            "preview_url": r2_url_preview,
            "original_url": r2_url_original,
            "metadata_used_for_sparse": metadata_text,
            "slug": payload["slug"],
            "collection_ids": membership["collection_ids"],
            "watermark": (
                {"id": payload["watermark_id"], "verified": watermark_verified}
                if watermark_id is not None
                else None
            ),
        }

    except HTTPException as he:
        raise he
    except Exception as e:
        # Cleanup?
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/ingest")
async def ingest_image(
    username: str = Depends(verify_credentials),
    file: UploadFile = File(...),
    title: str = Form(...),
    taken_time: Optional[str] = Form(None),
    camera: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    allow_duplicate: bool = Form(False),
    watermark: bool = Form(False),
):
    """
    Ingest an image sent directly as multipart form data:
    1. Get the image's dense (CLIP) embedding from the embedding service
    2. Refuse it (409) if it looks like an image already in the gallery, unless allow_duplicate
    3. With watermark, add an invisible TrustMark watermark (see _ingest_bytes)
    4. Save Preview & Original Versions to R2
    5. Generate Sparse Embedding from Metadata
    6. Save to Qdrant

    Hosts with request-body limits (e.g. Vercel) cannot use this for large files;
    use /upload/presign + /ingest/staged instead.
    """
    file_bytes = await file.read()
    async with _image_work:
        return await _ingest_bytes(
            file_bytes,
            title,
            taken_time,
            camera,
            description,
            allow_duplicate=allow_duplicate,
            watermark=watermark,
        )


# --- Browser -> R2 -> backend upload flow ---

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
ALLOWED_UPLOAD_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}
STAGING_KEY_RE = re.compile(
    rf"^{re.escape(STAGING_PREFIX)}[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}\.(jpg|png|webp)$"
)


class PresignFile(BaseModel):
    content_type: str
    size: int


class PresignRequest(BaseModel):
    files: List[PresignFile]


class PresignedUpload(BaseModel):
    key: str
    upload_url: str
    content_type: str


class StagedIngestRequest(BaseModel):
    key: str
    title: str
    taken_time: Optional[str] = None
    camera: Optional[str] = None
    description: Optional[str] = None
    # Explicit collections ([] = none); omit to let the server match the anchors
    collection_ids: Optional[List[str]] = None
    # Ingest even if the image looks like one already in the gallery (after the admin saw the 409)
    allow_duplicate: bool = False
    # Add an invisible TrustMark watermark before publishing
    watermark: bool = False
    # WebP quality and long edge of the published files; each left out keeps its default
    publish: PublishSettings = Field(default_factory=PublishSettings)


class StagedDiscardRequest(BaseModel):
    key: str


class StagedDescribeRequest(BaseModel):
    key: str


@app.post("/upload/presign", response_model=List[PresignedUpload])
async def presign_uploads(
    req: PresignRequest, username: str = Depends(verify_credentials)
):
    """
    Issue one presigned R2 PUT URL per file. The browser uploads the raw file
    straight to R2, then calls /ingest/staged with the returned key.
    """
    if not req.files or len(req.files) > 50:
        raise HTTPException(status_code=400, detail="Provide between 1 and 50 files")

    results = []
    for f in req.files:
        ext = ALLOWED_UPLOAD_TYPES.get(f.content_type)
        if ext is None:
            raise HTTPException(
                status_code=400, detail=f"Unsupported content type: {f.content_type}"
            )
        if f.size <= 0 or f.size > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=400,
                detail=f"File size must be between 1 byte and {MAX_UPLOAD_BYTES // 1024 // 1024} MB",
            )
        key = f"{STAGING_PREFIX}{uuid.uuid4()}.{ext}"
        url = await run_in_threadpool(presign_staging_put, key, f.content_type)
        results.append(PresignedUpload(key=key, upload_url=url, content_type=f.content_type))
    return results


async def _load_staged(key: str) -> bytes:
    """Validates a staging key and downloads the object (size-checked before reading)."""
    if not STAGING_KEY_RE.match(key):
        raise HTTPException(status_code=400, detail="Invalid staging key")
    try:
        size = await run_in_threadpool(get_object_size, key)
    except ClientError:
        raise HTTPException(status_code=404, detail="Staged upload not found")
    if size <= 0 or size > MAX_UPLOAD_BYTES:
        await run_in_threadpool(delete_object, key)
        raise HTTPException(status_code=413, detail="Staged file has invalid size")
    return await run_in_threadpool(download_object, key)


@app.post("/ingest/staged")
async def ingest_staged_image(
    req: StagedIngestRequest, username: str = Depends(verify_credentials)
):
    """
    Ingest an image the browser already uploaded to the R2 staging area: download
    it, run the normal ingest pipeline, then delete the staged object.
    """
    collection_ids = None
    if req.collection_ids is not None:
        # Reject unknown collections before downloading and publishing anything
        collection_ids = gc.dedupe(req.collection_ids)
        await _require_collections(collection_ids)
    async with _image_work:
        file_bytes = await _load_staged(req.key)
        result = await _ingest_bytes(
            file_bytes,
            req.title,
            req.taken_time,
            req.camera,
            req.description,
            collection_ids,
            allow_duplicate=req.allow_duplicate,
            watermark=req.watermark,
            publish=req.publish,
        )
    try:
        await run_in_threadpool(delete_object, req.key)
    except Exception as e:
        # The image is already published; a leftover staged object is swept by the lifecycle rule.
        print(f"Warning: failed to delete staged object {req.key}: {e}")
    return result


@app.post("/ingest/staged/describe", response_model=GenerateDescriptionResponse)
async def describe_staged_image(
    req: StagedDescribeRequest, username: str = Depends(verify_credentials)
):
    """
    Suggest a title and description for an image waiting in the staging area. The staged
    object stays: the admin ingests or discards it afterwards.
    """
    async with _image_work:
        file_bytes = await _load_staged(req.key)
        image_base64 = await _prepare_for_llm(file_bytes)
        del file_bytes
    # The LLM can take a while and needs no photo in memory: ingests go on meanwhile
    return await _describe_prepared(image_base64)


@app.post("/ingest/staged/discard")
async def discard_staged_image(
    req: StagedDiscardRequest, username: str = Depends(verify_credentials)
):
    """
    Delete a staged upload that will not be ingested, e.g. one the admin skipped as a
    duplicate. A refused ingest keeps its staged object so it can be repeated without
    uploading the file again.
    """
    if not STAGING_KEY_RE.match(req.key):
        raise HTTPException(status_code=400, detail="Invalid staging key")
    try:
        await run_in_threadpool(delete_object, req.key)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not discard the upload: {e}")
    return {"status": "discarded", "key": req.key}


class WatermarkCheckRequest(BaseModel):
    key: str


class WatermarkCheckResponse(BaseModel):
    found: bool
    # The id the watermark carries (16 hex digits), when one was found
    watermark_id: Optional[str] = None
    # The photo in the gallery that carries it; None for a mark that is not from this gallery
    image: Optional[SearchResult] = None


@app.post("/admin/watermark/detect", response_model=WatermarkCheckResponse)
async def admin_detect_watermark(
    req: WatermarkCheckRequest, username: str = Depends(verify_credentials)
):
    """
    Look for a TrustMark watermark in an image the browser uploaded to the staging area (see
    /upload/presign), also turned by 90, 180 and 270 degrees. The staged file is deleted whatever the
    outcome. A watermark this gallery wrote comes back with the photo it belongs to.
    """
    file_bytes = await _load_staged(req.key)
    try:
        await run_in_threadpool(delete_object, req.key)
    except Exception as e:
        print(f"Warning: failed to delete staged object {req.key}: {e}")
    try:
        found = await run_in_threadpool(read_photo, file_bytes, True)
    except WatermarkUnavailable as e:
        raise HTTPException(status_code=503, detail=f"Watermark check unavailable: {e}")
    except (UnidentifiedImageError, OSError, ValueError):
        raise HTTPException(status_code=400, detail="Could not read the image")
    if found is None:
        return WatermarkCheckResponse(found=False)

    watermark_id = format_watermark_id(found)
    point = await qdrant_wrapper.find_point_by_watermark(watermark_id)
    return WatermarkCheckResponse(
        found=True,
        watermark_id=watermark_id,
        image=_to_search_result(str(point.id), point.payload or {}) if point else None,
    )


async def _prepare_for_llm(file_bytes: bytes) -> str:
    """Compresses and resizes raw image bytes for the LLM captioner."""
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Empty file")
    try:
        return await run_in_threadpool(process_image_for_embedding, file_bytes)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


async def _describe_prepared(image_base64: str) -> GenerateDescriptionResponse:
    """Runs the LLM captioner on an image from _prepare_for_llm."""
    try:
        result = await description_generator.generate(image_base64)

        title, description = result.title.strip(), result.description.strip()
        if not title or not description:
            raise HTTPException(
                status_code=500, detail="LLM response missing title or description"
            )

        return GenerateDescriptionResponse(title=title, description=description)

    except HTTPException as he:
        raise he
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


async def _describe_bytes(file_bytes: bytes) -> GenerateDescriptionResponse:
    """Runs the LLM captioner on raw image bytes (downscaled first)."""
    return await _describe_prepared(await _prepare_for_llm(file_bytes))


@app.post("/generate-description", response_model=GenerateDescriptionResponse)
async def generate_description_endpoint(
    file: UploadFile = File(...), username: str = Depends(verify_credentials)
):
    """
    Generate title and description for an image using LLM.
    """
    return await _describe_bytes(await file.read())


# --- Admin: manage published images ---


class AdminImageList(BaseModel):
    items: List[SearchResult]
    next_cursor: Optional[str] = None
    total: int


class ImageUpdateRequest(BaseModel):
    """
    Partial update: omitted/null fields are left alone, an empty string clears an
    optional field. `title` can be changed but never blanked.
    """

    title: Optional[str] = None
    description: Optional[str] = None
    taken_time: Optional[str] = None
    camera: Optional[str] = None
    # Explicit collections ([] = none, and it sticks); omit to leave them as they are
    # (an image with none is matched against the anchors when its text changes)
    collection_ids: Optional[List[str]] = None


EDITABLE_FIELDS = ("title", "description", "taken_time", "camera")


def _to_search_result(point_id: str, payload: dict) -> SearchResult:
    return SearchResult(
        id=point_id,
        preview_url=payload.get("preview_url", ""),
        original_url=payload.get("original_url", ""),
        metadata=payload,
        score=1.0,
    )


async def _require_point(image_id: str):
    try:
        point = await qdrant_wrapper.get_point(image_id)
    except Exception:
        # Qdrant rejects ids that are neither integers nor UUIDs
        raise HTTPException(status_code=404, detail="Image not found")
    if not point:
        raise HTTPException(status_code=404, detail="Image not found")
    return point


@app.get("/admin/autocomplete/status")
async def admin_autocomplete_status(username: str = Depends(verify_credentials)):
    """
    State of the autocomplete index: whether a rebuild is running or scheduled (and in how
    many seconds), and when it was last built.
    """
    return autocomplete_manager.status()


@app.post("/autocomplete/build")
async def build_autocomplete(username: str = Depends(verify_credentials)):
    """
    Rebuild the autocomplete index from Qdrant right now, dropping any scheduled rebuild.
    Returns once the new index is live. Normally unnecessary: ingest, edits and deletes
    schedule a rebuild by themselves.
    """
    try:
        await autocomplete_manager.rebuild_now()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Autocomplete rebuild failed: {e}")
    return {"status": "success", "message": "Autocomplete index rebuilt."}


@app.get("/admin/images", response_model=AdminImageList)
async def admin_list_images(
    limit: int = Query(40, ge=1, le=100),
    cursor: Optional[str] = None,
    username: str = Depends(verify_credentials),
):
    """
    Stable, paginated listing of every image (unlike /gallery, which is a random feed).
    Pass the returned `next_cursor` to fetch the following page.
    """
    try:
        points, next_cursor = await qdrant_wrapper.scroll(limit=limit, offset=cursor)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not list images: {e}")

    total = await qdrant_wrapper.count()
    return AdminImageList(
        items=[_to_search_result(str(p.id), p.payload or {}) for p in points],
        next_cursor=str(next_cursor) if next_cursor is not None else None,
        total=total,
    )


@app.get("/admin/images/{image_id}", response_model=SearchResult)
async def admin_get_image(image_id: str, username: str = Depends(verify_credentials)):
    """One image with its whole payload (the public /image/{id} leaves `collections_opt_out` out)."""
    point = await _require_point(image_id)
    return _to_search_result(str(point.id), point.payload or {})


@app.patch("/admin/images/{image_id}", response_model=SearchResult)
async def admin_update_image(
    image_id: str,
    req: ImageUpdateRequest,
    username: str = Depends(verify_credentials),
):
    """
    Edit an image's metadata and re-embed it. The title, description, time and camera
    are all part of the text that gets indexed, so any change re-computes the sparse and
    `dense-text` vectors; the image vector is untouched. A new time also updates `taken_at`.
    """
    point = await _require_point(image_id)
    payload = point.payload or {}

    updates = {}
    for field in EDITABLE_FIELDS:
        value = getattr(req, field)
        if value is None:
            continue
        value = value.strip()
        if field == "title":
            if not value:
                raise HTTPException(status_code=400, detail="Title cannot be empty")
            updates[field] = value
        else:
            updates[field] = value or None

    changed = {k: v for k, v in updates.items() if payload.get(k) != v}
    if "taken_time" in changed:
        changed["taken_at"] = to_taken_at(changed["taken_time"])

    # Explicit membership from the admin; validated before anything is written
    membership: dict = {}
    if req.collection_ids is not None:
        ids = gc.dedupe(req.collection_ids)
        await _require_collections(ids)
        wanted = gc.membership_payload(ids, by_admin=True)
        if wanted != {
            "collection_ids": gc.current_membership(payload),
            "collections_opt_out": bool(payload.get("collections_opt_out")),
        }:
            membership = wanted

    if not changed and not membership:
        return _to_search_result(image_id, payload)

    merged = {**payload, **changed}
    if changed:
        # Embed first: if the embedding service fails nothing has been written yet.
        _, sparse_vec, text_dense_embedding = await _embed_metadata(
            merged.get("title", ""),
            merged.get("description"),
            merged.get("taken_time"),
            merged.get("camera"),
        )
        # New text for an image that is in no collection (and has not opted out): match it
        if req.collection_ids is None and gc.is_auto_eligible(payload):
            matched = await _auto_collections(
                text_dense_embedding, to_taken_at(merged.get("taken_time"))
            )
            if matched:
                membership = gc.membership_payload(matched, by_admin=False)
        merged.update(membership)
        async with _slug_lock:
            # A new title is a new address (one that makes the same slug is not)
            if "title" in changed and (
                not payload.get("slug")
                or gc.slugify(changed["title"], "photo") != gc.slugify(payload.get("title", ""), "photo")
            ):
                address = await _readdress_photo(image_id, payload, changed["title"])
                changed.update(address)
                merged.update(address)
            await qdrant_wrapper.update_metadata(
                point_id=image_id,
                text_dense_vector=text_dense_embedding,
                sparse_vector=sparse_vec,
                payload={**changed, **membership},
            )
    else:
        merged.update(membership)
        await qdrant_wrapper.set_membership({image_id: membership})

    # Autocomplete is built from titles and descriptions only
    if "title" in changed or "description" in changed:
        autocomplete_manager.schedule_rebuild()
    if membership:
        _invalidate_collections_cache()
    return _to_search_result(image_id, merged)


@app.delete("/admin/images/{image_id}")
async def admin_delete_image(
    image_id: str, username: str = Depends(verify_credentials)
):
    """
    Delete an image everywhere: the Qdrant point, its Redis pool/counter entries and the
    preview + original files in R2. Order matters: the point goes first so the gallery
    stops serving it immediately; a failure afterwards leaves only orphaned files or
    stale Redis entries (the gallery skips ids Qdrant no longer has), never a record
    pointing at missing files. Those leftovers are reported in `warnings`.
    """
    point = await _require_point(image_id)
    payload = point.payload or {}

    warnings: List[str] = []
    keys = []
    for field in ("preview_url", "original_url"):
        key = key_from_public_url(payload.get(field))
        if key:
            keys.append(key)
        elif payload.get(field):
            warnings.append(f"Not deleting {field}: unrecognised file {payload[field]}")

    await qdrant_wrapper.delete_point(image_id)
    autocomplete_manager.schedule_rebuild()
    if gc.current_membership(payload):
        _invalidate_collections_cache()

    try:
        pipe = redis_client.pipeline(transaction=False)
        pipe.zrem("gallery:pool:active", image_id)
        pipe.zrem("gallery:pool:explore", image_id)
        pipe.hdel("gallery:counters:click", image_id)
        pipe.hdel("gallery:counters:share", image_id)
        analytics.forget_photo(pipe, image_id)
        await pipe.execute()
    except Exception as e:
        print(f"Warning: failed to clean Redis entries for {image_id}: {e}")
        warnings.append(f"Redis cleanup failed: {e}")

    for key in keys:
        try:
            await run_in_threadpool(delete_object, key)
        except Exception as e:
            print(f"Warning: failed to delete {key} from R2: {e}")
            warnings.append(f"Storage delete failed for {key}: {e}")

    return {"status": "deleted", "id": image_id, "warnings": warnings}


@app.post(
    "/admin/images/{image_id}/describe", response_model=GenerateDescriptionResponse
)
async def admin_describe_image(
    image_id: str, username: str = Depends(verify_credentials)
):
    """
    Suggest a title and description for an already published image, read from the stored
    original (the preview is too heavily compressed to caption well).
    """
    point = await _require_point(image_id)
    key = key_from_public_url((point.payload or {}).get("original_url"))
    if not key:
        raise HTTPException(status_code=404, detail="Original file not found")
    try:
        file_bytes = await run_in_threadpool(download_object, key)
    except ClientError:
        raise HTTPException(status_code=404, detail="Original file not found")
    return await _describe_bytes(file_bytes)


# --- Admin: collections ---
#
# A collection is a user-facing group of images. Its title+description is embedded the way
# /search embeds a query (CLIP + MiniLM + BM25) and kept in a separate Qdrant collection; the
# images carry their membership in `collection_ids`.
#
# Collection -> images (the review when creating one, the order of its page, its cover) runs that
# text through the site's hybrid search. Image -> collections (automatic assignment) needs a yes
# or no, which the fused search score cannot give: RRF only reflects rank, and every query has a
# first result. So that direction compares MiniLM vectors against a cosine threshold.


class CollectionInfo(BaseModel):
    id: str
    # The collection's address on the site, from its title: /collections/{slug}
    slug: Optional[str] = None
    title: str
    description: Optional[str] = None
    threshold: float
    image_count: int
    # Admin-chosen cover; when unset the cover is the image closest to the collection's anchor
    cover_image_id: Optional[str] = None
    cover_preview_url: Optional[str] = None
    # Only photos taken in this window of whole days (YYYY-MM-DD, inclusive) are offered for the
    # collection or matched into it. Either side may be open; both None means no window.
    window_start: Optional[str] = None
    window_end: Optional[str] = None


class CollectionMatch(BaseModel):
    id: str
    title: str
    score: float
    threshold: float
    # False when the photo was taken outside the collection's window (or has no time and the
    # collection has a window); such a photo is never `matched`, whatever its score.
    in_window: bool = True
    matched: bool


class CollectionCreateRequest(BaseModel):
    title: str
    description: Optional[str] = None
    threshold: Optional[float] = Field(None, ge=0, le=1)
    # Images to put in right away (what the admin ticked on the review screen)
    image_ids: List[str] = []
    window_start: Optional[str] = None
    window_end: Optional[str] = None


class CollectionUpdateRequest(BaseModel):
    """Partial update; an empty `description`, `cover_image_id` or window side clears it."""

    title: Optional[str] = None
    description: Optional[str] = None
    threshold: Optional[float] = Field(None, ge=0, le=1)
    cover_image_id: Optional[str] = None
    window_start: Optional[str] = None
    window_end: Optional[str] = None


class CollectionPreviewRequest(BaseModel):
    title: str
    description: Optional[str] = None
    limit: int = Field(200, ge=1, le=500)
    # Only search photos taken in this window (see CollectionInfo)
    window_start: Optional[str] = None
    window_end: Optional[str] = None


class CollectionPreviewResponse(BaseModel):
    # Existing images in the order the site's search ranks them for the draft's text. Each
    # `score` is the image's MiniLM cosine to that text, the number thresholds are compared
    # with. `metadata` carries the image's current `collection_ids`, so the UI can tell which
    # ones are already placed.
    items: List[SearchResult]
    default_threshold: float


class CollectionRewriteRequest(BaseModel):
    title: str
    description: Optional[str] = None


class SuggestRequest(BaseModel):
    title: str
    description: Optional[str] = None
    taken_time: Optional[str] = None
    camera: Optional[str] = None


class MembershipRequest(BaseModel):
    image_ids: List[str]
    add: List[str] = []
    remove: List[str] = []


class MembershipItem(BaseModel):
    id: str
    collection_ids: List[str]
    collections_opt_out: bool


class MembershipResponse(BaseModel):
    updated: List[MembershipItem]
    missing: List[str]


MAX_MEMBERSHIP_IMAGES = 1000


def _collection_threshold(payload: dict) -> float:
    value = payload.get("threshold")
    return settings.DEFAULT_COLLECTION_THRESHOLD if value is None else float(value)


async def _require_collection(collection_id: str):
    try:
        point = await qdrant_wrapper.get_gallery_collection(collection_id)
    except Exception:
        # Qdrant rejects ids that are neither integers nor UUIDs
        raise HTTPException(status_code=404, detail="Collection not found")
    if not point:
        raise HTTPException(status_code=404, detail="Collection not found")
    return point


async def _require_collections(ids: List[str]):
    """400 unless every id is an existing collection."""
    if not ids:
        return
    known = {str(p.id) for p in await qdrant_wrapper.list_gallery_collections()}
    unknown = [i for i in ids if i not in known]
    if unknown:
        raise HTTPException(
            status_code=400, detail=f"Unknown collection(s): {', '.join(unknown)}"
        )


def _collection_window(payload: dict):
    return payload.get("window_start"), payload.get("window_end")


def _clean_window(start: Optional[str], end: Optional[str]):
    """A window as (start, end) "YYYY-MM-DD" strings, blank sides open. 400 when malformed
    or when it ends before it starts."""
    try:
        start, end = parse_day(start), parse_day(end)
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates must be YYYY-MM-DD")
    if start and end and end < start:
        raise HTTPException(status_code=400, detail="The window ends before it starts")
    return start, end


async def _score_collections(
    text_vector: List[float], taken_at: Optional[str]
) -> List[CollectionMatch]:
    """
    Every collection scored against an image's text vector, best first. A collection matches
    when the score reaches its threshold and the image was taken inside its window, if any.
    """
    points = await qdrant_wrapper.score_gallery_collections(text_vector)
    matches = []
    for p in points:
        payload = p.payload or {}
        threshold = _collection_threshold(payload)
        inside = in_window(taken_at, *_collection_window(payload))
        matches.append(
            CollectionMatch(
                id=str(p.id),
                title=payload.get("title", ""),
                score=p.score,
                threshold=threshold,
                in_window=inside,
                matched=inside and p.score >= threshold,
            )
        )
    return matches


async def _auto_collections(text_vector: List[float], taken_at: Optional[str]) -> List[str]:
    """
    Ids of the collections an image matches. Matching is a convenience: if it fails the
    image simply lands in none rather than the upload or edit failing.
    """
    try:
        return [m.id for m in await _score_collections(text_vector, taken_at) if m.matched]
    except Exception as e:
        print(f"Warning: collection matching failed: {e}")
        return []


def _clean_image_ids(ids: List[str]) -> List[str]:
    ids = gc.dedupe(ids)
    if len(ids) > MAX_MEMBERSHIP_IMAGES:
        raise HTTPException(
            status_code=400, detail=f"At most {MAX_MEMBERSHIP_IMAGES} images at a time"
        )
    for i in ids:
        try:
            uuid.UUID(i)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid image id: {i}")
    return ids


async def _fetch_images(ids: List[str]) -> dict:
    """id -> payload for the images that exist (unknown ids are left out)."""
    found = {}
    for i in range(0, len(ids), 200):
        for p in await qdrant_wrapper.get_points(ids[i : i + 200]):
            found[str(p.id)] = p.payload or {}
    return found


async def _change_membership(
    image_ids: List[str], add: List[str], remove: List[str], by_admin: bool = True
) -> MembershipResponse:
    images = await _fetch_images(image_ids)
    memberships = {}
    for image_id, payload in images.items():
        new_ids = gc.apply_membership(gc.current_membership(payload), add, remove)
        memberships[image_id] = gc.membership_payload(new_ids, by_admin)
    if memberships:
        await qdrant_wrapper.set_membership(memberships)
        _invalidate_collections_cache()
    return MembershipResponse(
        updated=[
            MembershipItem(
                id=i,
                collection_ids=m["collection_ids"],
                collections_opt_out=m["collections_opt_out"],
            )
            for i, m in memberships.items()
        ],
        missing=[i for i in image_ids if i not in images],
    )


def _collection_text(title: str, description: Optional[str]) -> str:
    """What a collection is searched and matched by."""
    return f"{title} {description or ''}".strip()


async def _embed_collection(title: str, description: Optional[str]) -> dict:
    """A collection's three vectors, keyed by the index each one is queried against."""
    try:
        image_vec, text_vec, sparse_vec = await _embed_query(_collection_text(title, description))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Embedding failed: {e}")
    return {"dense-image": image_vec, "dense-text": text_vec, "sparse": sparse_vec}


def _cosine(a: List[float], b: List[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


async def _collection_query(point):
    """
    The collection's (CLIP, MiniLM, BM25) query vectors. Collections copied from the v1 store
    have no CLIP vector yet; it is embedded and stored the first time it is needed. If that
    fails, CLIP is None and the collection is searched on its text alone for now.
    """
    vectors = point.vector if isinstance(point.vector, dict) else {}
    clip = vectors.get("dense-image")
    if clip is None:
        payload = point.payload or {}
        try:
            clip = await run_in_threadpool(
                embedding_client.get_embedding,
                text=_collection_text(payload.get("title", ""), payload.get("description")),
                is_query=True,
                model=settings.CLIP_MODEL,
            )
            await qdrant_wrapper.update_gallery_collection(
                str(point.id), {}, vectors={"dense-image": clip}
            )
        except Exception as e:
            print(f"Warning: could not add a CLIP vector to collection {point.id}: {e}")
            clip = None
    sparse = qdrant_wrapper.normalize_sparse_vector(vectors.get("sparse"))
    return clip, vectors.get("dense-text"), sparse


async def _rank_members(point, limit: int, offset: int, total: int):
    """
    A page of the collection's images, in the order the site's search ranks them for the
    collection's own text: the most representative first.
    """
    clip, text, sparse = await _collection_query(point)
    return await qdrant_wrapper.search(
        image_vector=clip,
        text_vector=text,
        sparse_vector=sparse,
        limit=limit,
        offset=offset,
        search_mode=SearchMode.HYBRID if clip is not None else SearchMode.TEXT_ONLY,
        query_filter=qdrant_wrapper.collection_filter(str(point.id)),
        # Each dense list then holds every member, so paging reaches all of them
        prefetch_limit=max(total, offset + limit),
    )


def _offset_cursor(cursor: Optional[str]) -> int:
    """Collection image lists page by position; the cursor is the next offset."""
    try:
        offset = int(cursor) if cursor else 0
        if offset < 0:
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid cursor")
    return offset


async def _collection_cover(point, image_count: int) -> Optional[dict]:
    """
    Payload of the collection's cover image: the admin's pick while it is still a member,
    otherwise the member the search ranks first for the collection's text.
    """
    collection_id = str(point.id)
    cover_id = (point.payload or {}).get("cover_image_id")
    if cover_id:
        try:
            candidate = await qdrant_wrapper.get_point(cover_id)
            if candidate and collection_id in gc.current_membership(candidate.payload or {}):
                return candidate.payload or {}
        except Exception:
            pass  # a deleted or invalid cover falls back to the best-ranked member
    if image_count:
        best = await _rank_members(point, limit=1, offset=0, total=image_count)
        if best:
            return best[0].payload or {}
    return None


async def _collection_info(point) -> CollectionInfo:
    collection_id = str(point.id)
    payload = point.payload or {}
    image_count = await qdrant_wrapper.count(qdrant_wrapper.collection_filter(collection_id))
    cover = await _collection_cover(point, image_count)

    return CollectionInfo(
        id=collection_id,
        slug=payload.get("slug"),
        title=payload.get("title", ""),
        description=payload.get("description"),
        threshold=_collection_threshold(payload),
        image_count=image_count,
        cover_image_id=payload.get("cover_image_id"),
        cover_preview_url=cover.get("preview_url") if cover else None,
        window_start=payload.get("window_start"),
        window_end=payload.get("window_end"),
    )


@app.get("/admin/collections", response_model=List[CollectionInfo])
async def admin_list_collections(username: str = Depends(verify_credentials)):
    """All collections, oldest first, with their image counts and covers."""
    points = await qdrant_wrapper.list_gallery_collections()
    points.sort(key=lambda p: (p.payload or {}).get("created_at", 0))
    return list(await asyncio.gather(*(_collection_info(p) for p in points)))


@app.post("/admin/collections", response_model=CollectionInfo)
async def admin_create_collection(
    req: CollectionCreateRequest, username: str = Depends(verify_credentials)
):
    """
    Create a collection and put `image_ids` in it. The images come from the review step
    (`/admin/collections/preview`), where the admin picked which matches to keep.
    """
    title = req.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title cannot be empty")
    description = (req.description or "").strip() or None
    window_start, window_end = _clean_window(req.window_start, req.window_end)
    image_ids = _clean_image_ids(req.image_ids)
    if image_ids:
        existing = await _fetch_images(image_ids)
        missing = [i for i in image_ids if i not in existing]
        if missing:
            raise HTTPException(
                status_code=400, detail=f"Unknown image(s): {', '.join(missing)}"
            )

    vectors = await _embed_collection(title, description)
    collection_id = str(uuid.uuid4())
    taken = gc.taken_slugs(await qdrant_wrapper.list_gallery_collections())
    await qdrant_wrapper.upsert_gallery_collection(
        collection_id=collection_id,
        vectors=vectors,
        payload={
            "title": title,
            "slug": gc.unique_slug(gc.slugify(title), taken),
            "former_slugs": [],
            "description": description,
            "threshold": (
                settings.DEFAULT_COLLECTION_THRESHOLD
                if req.threshold is None
                else req.threshold
            ),
            "cover_image_id": None,
            "window_start": window_start,
            "window_end": window_end,
            "created_at": time.time(),
        },
    )
    if image_ids:
        try:
            await _change_membership(image_ids, [collection_id], [])
        except Exception:
            # Do not leave a half-filled collection behind; the admin can simply retry
            try:
                await qdrant_wrapper.delete_gallery_collection(collection_id)
            except Exception as e:
                print(f"Warning: could not roll back collection {collection_id}: {e}")
            raise
    _invalidate_collections_cache()
    return await _collection_info(await _require_collection(collection_id))


@app.post("/admin/collections/preview", response_model=CollectionPreviewResponse)
async def admin_preview_collection(
    req: CollectionPreviewRequest, username: str = Depends(verify_credentials)
):
    """
    Review step for a new (or extended) collection: runs the draft title+description through
    the site's hybrid search and returns the results in that order, each scored with its
    MiniLM cosine to the text (what thresholds compare). Nothing is written. The UI pre-selects
    by threshold locally and then sends the kept ids to `POST /admin/collections`.
    """
    title = req.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title cannot be empty")
    window = _clean_window(req.window_start, req.window_end)
    vectors = await _embed_collection(title, (req.description or "").strip() or None)
    points = await qdrant_wrapper.search(
        image_vector=vectors["dense-image"],
        text_vector=vectors["dense-text"],
        sparse_vector=vectors["sparse"],
        limit=req.limit,
        query_filter=qdrant_wrapper.taken_between(*window),
        with_vectors=["dense-text"],
    )

    def cosine(p) -> float:
        stored = p.vector.get("dense-text") if isinstance(p.vector, dict) else None
        return _cosine(vectors["dense-text"], stored) if stored else 0.0

    return CollectionPreviewResponse(
        items=[
            SearchResult(
                id=str(p.id),
                preview_url=(p.payload or {}).get("preview_url", ""),
                original_url=(p.payload or {}).get("original_url", ""),
                metadata=p.payload or {},
                score=cosine(p),
            )
            for p in points
        ],
        default_threshold=settings.DEFAULT_COLLECTION_THRESHOLD,
    )


@app.post("/admin/collections/rewrite", response_model=GenerateDescriptionResponse)
async def admin_rewrite_collection(
    req: CollectionRewriteRequest, username: str = Depends(verify_credentials)
):
    """
    A more poetic title and description for a draft collection, from the same LLM (and
    structured output) as photo captions. Nothing is saved; the admin edits or keeps the text.
    """
    title = req.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title cannot be empty")
    try:
        result = await collection_writer.rewrite(title, (req.description or "").strip())
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Rewrite failed: {e}")
    title, description = result.title.strip(), result.description.strip()
    if not title:
        raise HTTPException(status_code=500, detail="LLM response missing a title")
    return GenerateDescriptionResponse(title=title, description=description)


@app.post("/admin/collections/suggest", response_model=List[CollectionMatch])
async def admin_suggest_collections(
    req: SuggestRequest, username: str = Depends(verify_credentials)
):
    """
    Which collections an image with this metadata would join, for the upload and edit forms.
    Every collection comes back with its score and threshold (best first); `matched` marks the
    ones to pre-select, the rest are near misses the admin may still want.
    """
    title = req.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title cannot be empty")
    # Same text as is stored for the image, so the score equals what ingest would compute
    taken_time = (req.taken_time or "").strip() or None
    _, _, vector = await _embed_metadata(
        title,
        (req.description or "").strip() or None,
        taken_time,
        (req.camera or "").strip() or None,
    )
    return await _score_collections(vector, to_taken_at(taken_time))


@app.get("/admin/collections/{collection_id}", response_model=CollectionInfo)
async def admin_get_collection(
    collection_id: str, username: str = Depends(verify_credentials)
):
    return await _collection_info(await _require_collection(collection_id))


@app.patch("/admin/collections/{collection_id}", response_model=CollectionInfo)
async def admin_update_collection(
    collection_id: str,
    req: CollectionUpdateRequest,
    username: str = Depends(verify_credentials),
):
    """
    Edit a collection. Changing its title or description re-embeds the anchor; the members
    are left as they are (use the review step again to find more images). A new threshold
    or window only affects matching from then on.
    """
    point = await _require_collection(collection_id)
    payload = point.payload or {}

    updates = {}
    if req.title is not None:
        title = req.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="Title cannot be empty")
        updates["title"] = title
    if req.description is not None:
        updates["description"] = req.description.strip() or None
    if req.threshold is not None:
        updates["threshold"] = req.threshold
    if req.window_start is not None or req.window_end is not None:
        # A side left out keeps its value; the result is checked as a whole
        updates["window_start"], updates["window_end"] = _clean_window(
            payload.get("window_start") if req.window_start is None else req.window_start,
            payload.get("window_end") if req.window_end is None else req.window_end,
        )
    if req.cover_image_id is not None:
        cover_id = req.cover_image_id.strip()
        if cover_id:
            cover_id = _clean_image_ids([cover_id])[0]
            cover = (await _fetch_images([cover_id])).get(cover_id)
            if cover is None or collection_id not in gc.current_membership(cover):
                raise HTTPException(
                    status_code=400, detail="Cover must be an image in this collection"
                )
        updates["cover_image_id"] = cover_id or None

    changed = {k: v for k, v in updates.items() if payload.get(k) != v}
    if "title" in changed and (
        not payload.get("slug")
        or gc.slugify(changed["title"]) != gc.slugify(payload.get("title", ""))
    ):
        changed.update(await _readdress(collection_id, payload, changed["title"]))
    if changed:
        vectors = None
        if "title" in changed or "description" in changed:
            merged = {**payload, **changed}
            vectors = await _embed_collection(merged.get("title", ""), merged.get("description"))
        await qdrant_wrapper.update_gallery_collection(collection_id, changed, vectors=vectors)
        _invalidate_collections_cache()
    return await _collection_info(await _require_collection(collection_id))


async def _readdress(collection_id: str, payload: dict, title: str) -> dict:
    """
    Payload keys that give a renamed collection the address of its new title. The old one
    keeps working: it moves to `former_slugs`, and the site redirects it to the new one.
    """
    others = gc.taken_slugs(
        await qdrant_wrapper.list_gallery_collections(), except_id=collection_id
    )
    slug = gc.unique_slug(gc.slugify(title), others)
    former = gc.dedupe([*(payload.get("former_slugs") or []), payload.get("slug")])
    return {"slug": slug, "former_slugs": [s for s in former if s != slug]}


async def _backfill_collection_slugs() -> int:
    """
    Give collections from before addresses existed theirs. The oldest go first, so when two
    titles make the same slug, the older collection gets it without a suffix.
    """
    points = await qdrant_wrapper.list_gallery_collections()
    points.sort(key=lambda p: (p.payload or {}).get("created_at", 0))
    taken = gc.taken_slugs(points)
    filled = 0
    for p in points:
        payload = p.payload or {}
        if payload.get("slug"):
            continue
        slug = gc.unique_slug(gc.slugify(payload.get("title", "")), taken)
        taken.add(slug)
        await qdrant_wrapper.update_gallery_collection(
            str(p.id), {"slug": slug, "former_slugs": payload.get("former_slugs") or []}
        )
        filled += 1
    if filled:
        _invalidate_collections_cache()
    return filled


@app.delete("/admin/collections/{collection_id}")
async def admin_delete_collection(
    collection_id: str, username: str = Depends(verify_credentials)
):
    """
    Delete a collection. Its images are not touched, they just leave the collection (and may
    be matched into others again). The members are cleaned first, so a failure midway leaves
    a collection that can simply be deleted again, never images pointing at a missing one.
    """
    await _require_collection(collection_id)
    members = qdrant_wrapper.collection_filter(collection_id)
    member_ids, offset = [], None
    while True:
        page, offset = await qdrant_wrapper.scroll(
            limit=200, offset=offset, scroll_filter=members
        )
        member_ids.extend(str(p.id) for p in page)
        if offset is None:
            break
    for i in range(0, len(member_ids), 200):
        await _change_membership(
            member_ids[i : i + 200], [], [collection_id], by_admin=False
        )
    await qdrant_wrapper.delete_gallery_collection(collection_id)
    _invalidate_collections_cache()
    return {"status": "deleted", "id": collection_id, "removed_images": len(member_ids)}


@app.get("/admin/collections/{collection_id}/images", response_model=AdminImageList)
async def admin_collection_images(
    collection_id: str,
    limit: int = Query(40, ge=1, le=100),
    cursor: Optional[str] = None,
    username: str = Depends(verify_credentials),
):
    """
    Paginated images of one collection, shaped like `GET /admin/images`, in the same order as
    on the site (most representative first).
    """
    point = await _require_collection(collection_id)
    offset = _offset_cursor(cursor)
    total = await qdrant_wrapper.count(qdrant_wrapper.collection_filter(collection_id))
    points = await _rank_members(point, limit, offset, total) if offset < total else []
    return AdminImageList(
        items=[_to_search_result(str(p.id), p.payload or {}) for p in points],
        next_cursor=str(offset + limit) if offset + limit < total else None,
        total=total,
    )


@app.post("/admin/images/membership", response_model=MembershipResponse)
async def admin_change_membership(
    req: MembershipRequest, username: str = Depends(verify_credentials)
):
    """
    Add images to and/or remove them from collections in one go (multi-select in the
    admin portal). Taking an image out of its last collection is remembered, so automatic
    assignment does not put it back. Images that no longer exist come back in `missing`.
    """
    image_ids = _clean_image_ids(req.image_ids)
    add, remove = gc.dedupe(req.add), gc.dedupe(req.remove)
    if not image_ids or not (add or remove):
        raise HTTPException(
            status_code=400, detail="Provide image_ids and something to add or remove"
        )
    if set(add) & set(remove):
        raise HTTPException(status_code=400, detail="Cannot add and remove the same collection")
    await _require_collections(add)
    return await _change_membership(image_ids, add, remove)


# --- Collections: public ---


class PublicCollection(BaseModel):
    id: str
    slug: Optional[str] = None
    title: str
    description: Optional[str] = None
    image_count: int
    cover_preview_url: Optional[str] = None


class CollectionImages(BaseModel):
    items: List[SearchResult]
    next_cursor: Optional[str] = None
    total: int


# The menu of every page lists collections, so the (comparatively expensive) listing is kept
# in memory. Any change made through this process drops it at once; the TTL only bounds how
# stale it can get when another instance made the change.
PUBLIC_COLLECTIONS_TTL_SECONDS = 300
_public_collections_cache: dict = {"at": 0.0, "items": None, "generation": 0}


def _invalidate_collections_cache():
    _public_collections_cache["items"] = None
    _public_collections_cache["generation"] += 1


def _to_public_collection(info: CollectionInfo) -> PublicCollection:
    return PublicCollection(
        id=info.id,
        slug=info.slug,
        title=info.title,
        description=info.description,
        image_count=info.image_count,
        cover_preview_url=info.cover_preview_url,
    )


@app.get("/collections", response_model=List[PublicCollection])
async def list_collections():
    """
    Every collection that has images, largest first (ties by title). The cover is the image
    closest to the collection's anchor unless the admin picked one.
    """
    cache = _public_collections_cache
    if cache["items"] is not None and time.time() - cache["at"] < PUBLIC_COLLECTIONS_TTL_SECONDS:
        return cache["items"]

    generation = cache["generation"]
    points = await qdrant_wrapper.list_gallery_collections()
    infos = await asyncio.gather(*(_collection_info(p) for p in points))
    items = [_to_public_collection(i) for i in infos if i.image_count > 0]
    items.sort(key=lambda c: (-c.image_count, c.title.lower()))
    if generation == cache["generation"]:  # nothing changed while this was being built
        cache.update(items=items, at=time.time())
    return items


async def _find_collection(ref: str):
    """A collection by its id, its address (slug), or an address it had before a rename."""
    if gc.is_uuid(ref):
        return await _require_collection(ref)
    point = await qdrant_wrapper.find_gallery_collection_by_slug(ref)
    if not point and ref != ref.lower():
        # Slugs are lower case; /collections/Formula-1 means formula-1
        point = await qdrant_wrapper.find_gallery_collection_by_slug(ref.lower())
    if not point:
        raise HTTPException(status_code=404, detail="Collection not found")
    return point


@app.get("/collections/{ref}", response_model=PublicCollection)
async def get_collection(ref: str):
    """
    A collection by its id or slug. A slug it had before a rename finds it too; the response
    carries the current `slug`, so the site can redirect to it.
    """
    return _to_public_collection(await _collection_info(await _find_collection(ref)))


@app.get("/collections/{ref}/images", response_model=CollectionImages)
async def get_collection_images(
    ref: str,
    limit: int = Query(40, ge=1, le=100),
    cursor: Optional[str] = None,
):
    """
    The images of a collection (by id or slug), most representative first: in the order the
    site's search ranks them for the collection's text. Pass the returned `next_cursor` to get
    the following page.
    """
    point = await _find_collection(ref)
    collection_id = str(point.id)
    offset = _offset_cursor(cursor)
    total = await qdrant_wrapper.count(qdrant_wrapper.collection_filter(collection_id))
    points = await _rank_members(point, limit, offset, total) if offset < total else []
    return CollectionImages(
        items=[
            SearchResult(
                id=str(p.id),
                preview_url=(p.payload or {}).get("preview_url", ""),
                original_url=(p.payload or {}).get("original_url", ""),
                metadata=_public_metadata(p.payload or {}),
                score=p.score,
            )
            for p in points
        ],
        next_cursor=str(offset + limit) if offset + limit < total else None,
        total=total,
    )


@app.post("/search", response_model=List[SearchResult])
async def search_images(request: SearchRequest):
    """
    Search for images using text query.
    1. Get the CLIP embedding of the query (matches `dense-image`)
    2. Get the MiniLM embedding of the query (matches `dense-text`)
    3. Get Sparse Embedding for Query (Text)
    4. Retrieve from Qdrant
    Only the embeddings the chosen search_mode actually uses are requested.
    """
    try:
        print("Getting embeddings for search query...")
        image_vec, text_vec, sparse_vec = await _embed_query(request.query, request.search_mode)

        print("Searching Qdrant...")
        # 4. Search
        results = await qdrant_wrapper.search(
            image_vector=image_vec,
            text_vector=text_vec,
            sparse_vector=sparse_vec,
            limit=request.limit,
            similarity_threshold=request.similarity_threshold,
            search_mode=request.search_mode,
        )

        print(results)

        # Format results
        output = []
        for hit in results:
            output.append(
                SearchResult(
                    id=str(hit.id),
                    preview_url=hit.payload.get("preview_url", ""),
                    original_url=hit.payload.get("original_url", ""),
                    metadata=_public_metadata(hit.payload),
                    score=hit.score,
                )
            )

        return output

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/similar-to", response_model=List[SearchResult])
async def similar_to_image(request: SimilarToRequest):
    """
    Find similar images based on an existing image URL.
    1. Check if image URL exists in Qdrant
    2. Retrieve the image's stored vectors (dense-image + dense-text + sparse)
    3. Perform a hybrid search
    4. Return results in the same schema as /search
    """
    try:
        point = await qdrant_wrapper.find_point_by_image_url(request.image_url)
        if not point:
            raise HTTPException(status_code=404, detail="image_url not found")

        vectors = getattr(point, "vector", None) or getattr(point, "vectors", None)
        if not vectors:
            raise HTTPException(status_code=500, detail="Vectors not found for image")

        # Each stored vector is queried against its own named vector: the two
        # dense spaces (CLIP 768-d, MiniLM 384-d) are not interchangeable.
        image_vector = vectors.get("dense-image")
        text_vector = vectors.get("dense-text")
        sparse_vector = vectors.get("sparse")

        if image_vector is None or text_vector is None or sparse_vector is None:
            raise HTTPException(status_code=500, detail="Required vectors missing")

        sparse_vec = qdrant_wrapper.normalize_sparse_vector(sparse_vector)

        # Fetch one extra to allow removing the original image from results
        results = await qdrant_wrapper.search(
            image_vector=image_vector,
            text_vector=text_vector,
            sparse_vector=sparse_vec,
            limit=request.limit + 1,
        )

        output = []
        for hit in results:
            if (
                hit.payload.get("original_url") == request.image_url
                or hit.payload.get("preview_url") == request.image_url
            ):
                continue
            output.append(
                SearchResult(
                    id=str(hit.id),
                    preview_url=hit.payload.get("preview_url", ""),
                    original_url=hit.payload.get("original_url", ""),
                    metadata=_public_metadata(hit.payload),
                    score=hit.score,
                )
            )

        return output[: request.limit]

    except HTTPException as he:
        raise he
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# Impressions an image gets in the explore pool before it graduates to the hot pool only.
EXPLORE_GRADUATION_IMPRESSIONS = 10


def _feed_item(point) -> SearchResult:
    return SearchResult(
        id=str(point.id),
        preview_url=point.payload.get("preview_url", ""),
        original_url=point.payload.get("original_url", ""),
        metadata=_public_metadata(point.payload),
        score=1.0,  # Default score for browsing
    )


def _encode_cursor(state: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(state, separators=(",", ":")).encode()).decode()


def _timeline_cursor(cursor: Optional[str]) -> dict:
    """
    Where a time-ordered page starts: at a time, leaving out the photos already shown at it,
    or, once every dated photo has been shown, at an offset among the undated ones.
    """
    if not cursor:
        return {"at": None, "skip": []}
    try:
        state = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if "undated" in state:
            offset = state["undated"]
            if offset is not None:
                uuid.UUID(offset)
            return {"undated": offset}
        at, skip = state["at"], state["skip"]
        if to_taken_at(at) != at or not all(isinstance(i, str) for i in skip):
            raise ValueError
        return {"at": at, "skip": skip}
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid cursor")


async def _timeline_page(newest_first: bool, limit: int, cursor: Optional[str]) -> GalleryResponse:
    """
    Every photo by the time it was taken; the ones with no time come last in both orders.
    Several photos can share a time (a day given without the hour), so the cursor keeps the
    ones already shown at the last time, and the next page starts at that time without them.
    """
    limit = max(1, min(limit, 100))
    state = _timeline_cursor(cursor)
    points = []
    if "undated" not in state:
        points = await qdrant_wrapper.scroll_by_taken_at(
            limit, newest_first, start_from=state["at"], skip=state["skip"]
        )
        if len(points) == limit:
            last = points[-1].payload.get("taken_at")
            skip = [str(p.id) for p in points if p.payload.get("taken_at") == last]
            if last == state["at"]:
                skip += state["skip"]
            return GalleryResponse(
                items=[_feed_item(p) for p in points],
                next_cursor=_encode_cursor({"at": last, "skip": skip}),
            )
        state = {"undated": None}

    undated, offset = await qdrant_wrapper.scroll(
        limit=limit - len(points),
        offset=state["undated"],
        scroll_filter=qdrant_wrapper.undated(),
    )
    points += undated
    return GalleryResponse(
        items=[_feed_item(p) for p in points],
        next_cursor=_encode_cursor({"undated": str(offset)}) if offset is not None else None,
    )


@app.post("/gallery", response_model=GalleryResponse)
async def get_gallery(request: FeedRequest):
    """
    Get dynamic waterfall images using Redis Waterfall logic, or, with a time `order`,
    every image by the time it was taken (paged with `cursor`; `seen_ids` is not used).
    """
    if request.order != "default":
        try:
            return await _timeline_page(request.order == "newest", request.limit, request.cursor)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    try:
        limit = request.limit
        seen_set = set(request.seen_ids)

        # Calculate roughly 90% hot, 10% cold
        hot_limit = int(limit * 0.9)
        cold_limit = limit - hot_limit

        # Dynamically calculate how many items to fetch from Redis to guarantee enough unseen images
        fetch_count = len(seen_set) + limit + 20

        # 1. Fetch hot images (Exploit)
        # Fetch enough to account for seen_ids
        hot_pool = await redis_client.zrevrange("gallery:pool:active", 0, fetch_count)
        # A malformed id would fail the whole Qdrant retrieve below
        available_hot = [
            cid for cid in hot_pool if cid not in seen_set and gc.is_canonical_uuid(cid)
        ]
        hot_ids = available_hot[:hot_limit]

        # 2. Fetch cold images (Explore)
        # zrange returns ascending by score (impression count), so least-shown items come first
        cold_pool = await redis_client.zrange("gallery:pool:explore", 0, fetch_count)
        # Exclude IDs already in hot_ids and seen_ids; preserve ascending score order
        available_cold = [
            cid
            for cid in cold_pool
            if cid not in seen_set and cid not in hot_ids and gc.is_canonical_uuid(cid)
        ]

        # Take least-shown items first (front of list has lowest impression counts).
        # Shuffle only within a small candidate window to add variety without causing repeats.
        candidate_window = available_cold[: cold_limit * 3]
        random.shuffle(candidate_window)
        cold_ids = candidate_window[:cold_limit]

        # 3. Combine and shuffle
        final_ids = hot_ids + cold_ids
        random.shuffle(final_ids)

        if not final_ids:
            return GalleryResponse(items=[], next_cursor=None)

        # 4. Fetch metadata from Qdrant
        points = await qdrant_wrapper.client.retrieve(
            collection_name=settings.COLLECTION_NAME, ids=final_ids
        )

        points_map = {str(p.id): p for p in points}

        items = [_feed_item(points_map[pid]) for pid in final_ids if pid in points_map]

        # 5. Async trigger impressions for explore images
        # For simplicity and speed in Redis, we await them directly, it's very fast
        for cid in cold_ids:
            await redis_client.zincrby("gallery:pool:explore", 1, cid)
            await redis_client.zincrby("gallery:pool:active", 1, cid)

            # Check graduation: remove from explore pool after enough impressions
            score = await redis_client.zscore("gallery:pool:explore", cid)
            if score and score >= EXPLORE_GRADUATION_IMPRESSIONS:
                await redis_client.zrem("gallery:pool:explore", cid)

        return GalleryResponse(items=items, next_cursor=None)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class InteractRequest(BaseModel):
    image_id: uuid.UUID
    action_type: Literal["click", "share"]
    # How a share happened: the link was copied, or the full-size photo was opened
    method: Optional[Literal["copy_link", "original"]] = None
    # Who did it (a keyed hash, a city, a device), from the frontend's server. Only used when the
    # request carries the admin credentials, so a visitor cannot write analytics by calling this directly.
    context: Optional[dict] = None


INTERACTION_WEIGHTS = {"click": 2, "share": 4}

optional_security = HTTPBasic(auto_error=False)


def _is_admin(credentials: Optional[HTTPBasicCredentials]) -> bool:
    """Whether these are the admin credentials; False (never an error) for none or wrong ones."""
    expected_username = os.getenv("ADMIN_USERNAME")
    expected_password = os.getenv("ADMIN_PASSWORD")
    if not credentials or not expected_username or not expected_password:
        return False
    return secrets.compare_digest(
        credentials.username.encode("utf-8"), expected_username.encode("utf-8")
    ) & secrets.compare_digest(
        credentials.password.encode("utf-8"), expected_password.encode("utf-8")
    )


async def _record_interaction(image_id: str, action: str, method: Optional[str], ctx: dict):
    """Runs after the response is sent: analytics must never slow down or fail an interaction."""
    try:
        await analytics.record(redis_client, image_id, action, method, ctx)
    except Exception as e:
        print(f"Warning: could not record interaction analytics: {e}")


@app.post("/interact")
async def interact_image(
    request: InteractRequest,
    background: BackgroundTasks,
    credentials: Optional[HTTPBasicCredentials] = Depends(optional_security),
):
    """
    Interaction loop for tracking clicks and shares. This endpoint is public, so it only scores
    images already in the pool (which holds every ingested image): XX keeps it from adding members.
    An unknown id gets the same response, so this cannot be used to probe which ids exist.
    The analytics record (who, from where) is written in the background, and only for known images.
    """
    try:
        image_id = str(request.image_id)
        action = request.action_type
        score = await redis_client.zadd(
            "gallery:pool:active",
            {image_id: INTERACTION_WEIGHTS[action]},
            xx=True,
            incr=True,
        )
        if score is not None:
            await redis_client.hincrby(f"gallery:counters:{action}", image_id, 1)
            ctx = analytics.clean_context(request.context) if _is_admin(credentials) else None
            if ctx:
                background.add_task(_record_interaction, image_id, action, request.method, ctx)
        return {"status": "success"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/generate-random-query")
async def generate_random_query_endpoint(count: int = Query(1, ge=1, le=5)):
    """
    Pop `count` different random search queries from the Redis queue (the site shows a few
    as suggestions under its search box). Queries are LLM-rewritten from the title +
    description of random gallery images, with their embeddings pre-warmed. Falls back to
    a static list if the queue is empty or unavailable. `query` is the first of `queries`.
    """
    try:
        queries = await random_query_manager.next_queries(count)
        return {"query": queries[0], "queries": queries}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


DECAY_INTERVAL_SECONDS = 7200  # Decay at most once every 2 hours
DECAY_FACTOR = 0.98
DECAY_FLOOR = 0.1  # Scores below this collapse to 0
DECAY_BATCH = 500


async def _decay_active_pool(manual: bool = False) -> int:
    """
    Multiplicatively decay every score in the active pool; returns how many scores changed.

    Runs from a background loop (or the admin's "decay now"), not in a feed request, and
    batches writes into pipelines, so a large pool cannot stall the caller. The time and
    size of the run are kept in `gallery:decay:last` for the admin.
    """
    photos = await redis_client.zrange(
        "gallery:pool:active", 0, -1, withscores=True
    )

    pipe = redis_client.pipeline(transaction=False)
    pending = 0
    for photo_id, score in photos:
        if score == 0:
            continue
        new_score = score * DECAY_FACTOR
        if new_score < DECAY_FLOOR:
            new_score = 0
        pipe.zadd("gallery:pool:active", {photo_id: new_score})
        pending += 1
        if pending % DECAY_BATCH == 0:
            await pipe.execute()

    if pending % DECAY_BATCH:
        await pipe.execute()

    await redis_client.hset(
        "gallery:decay:last",
        mapping={"at": time.time(), "count": pending, "manual": int(manual)},
    )
    print(f"Decay applied to {pending} photos.")
    return pending


DECAY_CHECK_INTERVAL_SECONDS = 600  # How often the background loop tries to open a window


async def _acquire_decay_window() -> bool:
    """
    SET NX EX is atomic, so exactly one caller wins each decay window, even across
    processes, replicas and concurrent /health hits. The key expiring re-opens it.
    """
    acquired = await redis_client.set(
        "gallery:decay:lock",
        time.time(),
        nx=True,
        ex=DECAY_INTERVAL_SECONDS,
    )
    return bool(acquired)


async def _decay_loop():
    """
    Background scheduler: wake up periodically and decay the active pool whenever the
    window is open. Because the lock outlives restarts, redeploying does not cause
    extra decays, and a restart after a long outage catches up immediately.
    """
    while True:
        try:
            if await _acquire_decay_window():
                await _decay_active_pool()
        except Exception as e:
            print(f"Decay loop error: {e}")
        await asyncio.sleep(DECAY_CHECK_INTERVAL_SECONDS)


# --- Admin: recommendation pools ---

# The feed's two pools: `active` (hot) is served highest score first, `explore` (new) lowest
# impression count first, so a rank is always the position in the order the feed reads it.
POOL_KEYS = {"active": "gallery:pool:active", "explore": "gallery:pool:explore"}
PoolName = Literal["active", "explore"]


class PoolEntry(BaseModel):
    id: str
    rank: int  # 1-based, in the order the feed reads the pool
    score: float
    title: Optional[str] = None
    preview_url: Optional[str] = None
    clicks: int = 0
    shares: int = 0
    # False for an id Qdrant no longer has (the feed skips it)
    in_library: bool = True


class PoolPage(BaseModel):
    pool: PoolName
    total: int
    offset: int
    items: List[PoolEntry]


class PoolRank(BaseModel):
    pool: PoolName
    id: str
    rank: int
    score: float
    total: int


class PoolScoreRequest(BaseModel):
    score: float = Field(ge=0, le=1e9, allow_inf_nan=False)


async def _pool_rank(pool: str, image_id: str) -> Optional[PoolRank]:
    key = POOL_KEYS[pool]
    pipe = redis_client.pipeline(transaction=False)
    pipe.zrevrank(key, image_id) if pool == "active" else pipe.zrank(key, image_id)
    pipe.zscore(key, image_id)
    pipe.zcard(key)
    rank, score, total = await pipe.execute()
    if rank is None:
        return None
    return PoolRank(pool=pool, id=image_id, rank=rank + 1, score=score, total=total)


@app.get("/admin/pools")
async def admin_pools_status(username: str = Depends(verify_credentials)):
    """
    Size of each pool, the decay settings, the last decay (scheduled or manual) and
    how long until the next scheduled one may run.
    """
    pipe = redis_client.pipeline(transaction=False)
    for key in POOL_KEYS.values():
        pipe.zcard(key)
    pipe.ttl("gallery:decay:lock")
    pipe.hgetall("gallery:decay:last")
    *sizes, ttl, last = await pipe.execute()
    return {
        "pools": dict(zip(POOL_KEYS, sizes)),
        "graduation_impressions": EXPLORE_GRADUATION_IMPRESSIONS,
        "decay": {
            "factor": DECAY_FACTOR,
            "floor": DECAY_FLOOR,
            "interval_seconds": DECAY_INTERVAL_SECONDS,
            # The background loop checks every DECAY_CHECK_INTERVAL_SECONDS once the window opens
            "seconds_until_next": max(ttl, 0),
            "last_run_at": float(last["at"]) if last else None,
            "last_run_count": int(last["count"]) if last else None,
            "last_run_manual": last.get("manual") == "1" if last else None,
        },
    }


@app.get("/admin/pools/{pool}", response_model=PoolPage)
async def admin_pool_page(
    pool: PoolName,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    username: str = Depends(verify_credentials),
):
    """
    A page of a pool's ranking, in the order the feed reads it, with each image's title,
    preview and click/share counters.
    """
    key = POOL_KEYS[pool]
    read = redis_client.zrevrange if pool == "active" else redis_client.zrange
    entries = await read(key, offset, offset + limit - 1, withscores=True)
    total = await redis_client.zcard(key)

    if not entries:
        return PoolPage(pool=pool, total=total, offset=offset, items=[])

    ids = [image_id for image_id, _ in entries]
    pipe = redis_client.pipeline(transaction=False)
    pipe.hmget("gallery:counters:click", ids)
    pipe.hmget("gallery:counters:share", ids)
    clicks, shares = await pipe.execute()

    # A malformed id would fail the whole Qdrant retrieve
    points = await qdrant_wrapper.get_points([i for i in ids if gc.is_canonical_uuid(i)])
    payloads = {str(p.id): p.payload or {} for p in points}

    items = []
    for n, (image_id, score) in enumerate(entries):
        payload = payloads.get(image_id)
        items.append(
            PoolEntry(
                id=image_id,
                rank=offset + n + 1,
                score=score,
                title=payload.get("title") if payload else None,
                preview_url=payload.get("preview_url") if payload else None,
                clicks=int(clicks[n] or 0),
                shares=int(shares[n] or 0),
                in_library=payload is not None,
            )
        )
    return PoolPage(pool=pool, total=total, offset=offset, items=items)


@app.get("/admin/pools/{pool}/{image_id}", response_model=PoolRank)
async def admin_pool_rank(
    pool: PoolName, image_id: str, username: str = Depends(verify_credentials)
):
    """Where one image stands in a pool. 404 when it is not in it (e.g. graduated from explore)."""
    found = await _pool_rank(pool, image_id)
    if not found:
        raise HTTPException(status_code=404, detail="Not in this pool")
    return found


@app.put("/admin/pools/{pool}/{image_id}", response_model=PoolRank)
async def admin_set_pool_score(
    pool: PoolName,
    image_id: str,
    req: PoolScoreRequest,
    username: str = Depends(verify_credentials),
):
    """
    Set an image's score in a pool. An image that is not in the pool (one that graduated
    from explore, say) is put back in, as long as it is in the library.
    """
    key = POOL_KEYS[pool]
    if await redis_client.zscore(key, image_id) is None:
        await _require_point(image_id)
    await redis_client.zadd(key, {image_id: req.score})
    return await _pool_rank(pool, image_id)


@app.post("/admin/pools/decay")
async def admin_decay_now(username: str = Depends(verify_credentials)):
    """
    Decay the active pool once, now. This is an extra decay: the scheduled ones keep
    their own window.
    """
    try:
        decayed = await _decay_active_pool(manual=True)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Decay failed: {e}")
    return {"status": "success", "decayed": decayed}


@app.post("/admin/pools/{pool}/clear")
async def admin_clear_pool(pool: PoolName, username: str = Depends(verify_credentials)):
    """
    `active`: every score back to 0 (the photos stay, since the pool is the whole library).
    `explore`: empty the pool, so no photo is shown as new until the next upload.
    """
    key = POOL_KEYS[pool]
    count = await redis_client.zcard(key)
    if pool == "active":
        # A union of the set with itself at weight 0 zeroes every score in one atomic command
        await redis_client.zunionstore(key, {key: 0})
    else:
        await redis_client.delete(key)
    return {"status": "success", "cleared": count}


@app.post("/admin/pools/reset")
async def admin_reset_pools(username: str = Depends(verify_credentials)):
    """
    Start the pools over, as init_redis_pools.py does: every photo in the library in both pools
    at 0, and the click/share counters cleared. The new pools are built under temporary keys
    and swapped in at once, so the feed never reads a half-built pool.
    """
    staging = {key: f"{key}:rebuild" for key in POOL_KEYS.values()}
    await redis_client.delete(*staging.values())
    total, offset = 0, None
    while True:
        points, offset = await qdrant_wrapper.scroll(limit=500, offset=offset)
        if points:
            members = {str(p.id): 0 for p in points}
            pipe = redis_client.pipeline(transaction=False)
            for temp in staging.values():
                pipe.zadd(temp, members)
            await pipe.execute()
            total += len(points)
        if offset is None:
            break

    pipe = redis_client.pipeline(transaction=True)
    for key, temp in staging.items():
        # RENAME fails on a missing key (an empty library); drop the pool instead
        pipe.rename(temp, key) if total else pipe.delete(key)
    pipe.delete("gallery:counters:click", "gallery:counters:share")
    await pipe.execute()
    return {"status": "success", "photos": total}


# --- Admin: analytics ---


async def _titles(ids: List[str]) -> dict:
    """Title and preview of each id Qdrant still has."""
    points = await qdrant_wrapper.get_points([i for i in set(ids) if i and gc.is_canonical_uuid(i)])
    return {str(p.id): p.payload or {} for p in points}


@app.get("/admin/analytics/overview")
async def admin_analytics_overview(
    days: int = Query(30, ge=1, le=analytics.RETENTION_DAYS),
    username: str = Depends(verify_credentials),
):
    """Clicks, shares and visitors over the last `days` UTC days: per day, top cities, top photos."""
    data = await analytics.overview(redis_client, days)
    payloads = await _titles([p["id"] for p in data["top_photos"]])
    photos = []
    for entry in data["top_photos"]:
        payload = payloads.get(entry["id"])
        if payload is None:  # deleted since
            continue
        photos.append({**entry, "title": payload.get("title"), "preview_url": payload.get("preview_url")})
    data["top_photos"] = photos
    return data


@app.get("/admin/analytics/images/{image_id}")
async def admin_analytics_image(image_id: str, username: str = Depends(verify_credentials)):
    """Who interacted with one photo, from which cities, and what each did."""
    if not gc.is_canonical_uuid(image_id):
        raise HTTPException(status_code=400, detail="Not a photo id")
    pipe = redis_client.pipeline(transaction=False)
    pipe.hget("gallery:counters:click", image_id)
    pipe.hget("gallery:counters:share", image_id)
    clicks, shares = await pipe.execute()
    data = await analytics.photo_detail(redis_client, image_id)
    payload = (await _titles([image_id])).get(image_id)
    return {
        **data,
        "title": payload.get("title") if payload else None,
        "preview_url": payload.get("preview_url") if payload else None,
        "in_library": payload is not None,
        # Counted since the pools were last reset, whatever the retention window
        "clicks_total": int(clicks or 0),
        "shares_total": int(shares or 0),
    }


@app.get("/admin/analytics/visitors/{visitor}")
async def admin_analytics_visitor(visitor: str, username: str = Depends(verify_credentials)):
    """One anonymous visitor's trail across photos."""
    if not analytics.is_visitor_id(visitor):
        raise HTTPException(status_code=400, detail="Not a visitor id")
    data = await analytics.visitor_journey(redis_client, visitor)
    payloads = await _titles([e["image_id"] for e in data["events"]])
    for event in data["events"]:
        payload = payloads.get(event["image_id"])
        event["title"] = payload.get("title") if payload else None
        event["preview_url"] = payload.get("preview_url") if payload else None
        event["in_library"] = payload is not None
    return data


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "ok"}
