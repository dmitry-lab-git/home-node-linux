from datetime import date, datetime, timezone
import hashlib
from io import BytesIO
import json
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_DNS, UUID, uuid5

from db_connection import get_cursor
from fastapi import APIRouter, HTTPException, Request
from starlette.datastructures import UploadFile

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None
    ImageOps = None

router = APIRouter()
MAX_IMAGE_SIDE = 1600
JPEG_QUALITY = 78

def _uid(key: str) -> str:
    return str(uuid5(NAMESPACE_DNS, f"dev.dmitrylab.household.{key}"))

KIND_BY_ID = {_uid("kind.purchase"): "purchase", _uid("kind.work"): "work"}
VALID_SCHEMAS = (
    "culina", "gardening", "infrastructure", "medicine",
    "network", "projects", "repair", "texere",
)
SCHEMA_BY_ID = {_uid(f"schema.{name}"): name for name in VALID_SCHEMAS}
PRIORITY_BY_ID = {_uid(f"priority.{i}"): i for i in (1, 2, 3)}

INSERT_REQUEST_SQL = """
    INSERT INTO procurement.requests (
        id, request_kind, target_schema, title, details,
        quantity, unit, estimated_cost, currency, priority,
        needed_by, location_text, latitude, longitude,
        attachments, source_app, requested_at
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
    ON CONFLICT (id) DO UPDATE
        SET attachments = CASE
            WHEN jsonb_array_length(EXCLUDED.attachments) > 0 THEN EXCLUDED.attachments
            ELSE procurement.requests.attachments
        END
"""

INSERT_BLOB_SQL = """
    INSERT INTO procurement.request_attachments (
        request_id, file_name, mime_type,
        orig_size_bytes, stored_size_bytes, sha256, content
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (file_name, sha256) DO UPDATE
        SET request_id = COALESCE(procurement.request_attachments.request_id, EXCLUDED.request_id)
"""

def _compress_image(blob: bytes, fallback_mime: str) -> tuple[bytes, str]:
    if Image is None or ImageOps is None:
        return blob, fallback_mime
    try:
        with Image.open(BytesIO(blob)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
            out = buf.getvalue()
            return (out, "image/jpeg") if len(out) < len(blob) else (blob, fallback_mime)
    except Exception:
        return blob, fallback_mime

def _normalize_record(
    raw: dict[str, Any],
    blob_meta: dict[str, dict[str, Any]],
    source_app: str,
) -> tuple[tuple[Any, ...], list[str]]:
    rec_id = str(UUID(str(raw["id"])))
    kind = str(raw.get("request_kind") or "").strip()
    if kind not in ("purchase", "work"):
        kind = KIND_BY_ID.get(str(raw.get("type_id") or ""), "purchase")
    schema = str(raw.get("target_schema") or "").strip()
    details = raw.get("details")
    if schema not in VALID_SCHEMAS:
        cat_id = str(raw.get("category_id") or "")
        if cat_id in SCHEMA_BY_ID:
            schema = SCHEMA_BY_ID[cat_id]
        else:
            schema = "projects"
            prop = raw.get("proposed_category")
            if isinstance(prop, dict) and prop.get("name"):
                note = f"Категория: {prop['name']}"
                details = f"{details}\n{note}" if details else note
    title = str(raw.get("title") or raw.get("transaction_name") or "").strip() or f"Заявка {rec_id[:8]}"
    prio = raw.get("priority")
    if not isinstance(prio, int) or not (1 <= prio <= 3):
        prio = PRIORITY_BY_ID.get(str(raw.get("account_id") or ""), 2)
    currency = str(raw.get("currency") or "KZT").strip().upper()[:3] or "KZT"
    needed_by = date.fromisoformat(raw["needed_by"]) if raw.get("needed_by") else None
    req_raw = raw.get("requested_at") or raw.get("confirmed_at") or raw.get("captured_at")
    requested_at = (
        datetime.fromisoformat(req_raw.replace("Z", "+00:00"))
        if isinstance(req_raw, str) and req_raw.strip()
        else datetime.now(timezone.utc)
    )
    att_out: list[dict[str, Any]] = []
    linked: list[str] = []
    for item in raw.get("attachments") or []:
        fname = Path(item["file_name"] if isinstance(item, dict) else str(item)).name
        linked.append(fname)
        att_out.append(blob_meta.get(fname, {"file_name": fname}))
    params = (
        rec_id, kind, schema, title, details,
        raw.get("quantity"), raw.get("unit"), raw.get("estimated_cost"),
        currency, prio, needed_by,
        raw.get("location_text"), raw.get("latitude"), raw.get("longitude"),
        json.dumps(att_out, ensure_ascii=False),
        str(raw.get("source_app") or source_app),
        requested_at,
    )
    return params, linked

@router.post("/api/v1/projects/{project}/household/batches")
@router.post("/api/v1/projects/{project}/procurement/batches")
async def ingest_procurement_batch(project: str, request: Request) -> dict[str, Any]:
    form = await request.form()
    manifest_raw = form.get("manifest")
    if not manifest_raw:
        raise HTTPException(status_code=422, detail="Missing manifest field")
    manifest = json.loads(
        (await manifest_raw.read()).decode("utf-8")
        if isinstance(manifest_raw, UploadFile)
        else str(manifest_raw)
    )
    source_app = str(manifest.get("source_app") or "dev.dmitrylab.household")
    uploads: dict[str, bytes] = {}
    for field, val in form.multi_items():
        if field == "manifest" or not isinstance(val, UploadFile):
            continue
        blob = await val.read()
        uploads[field] = blob
        if val.filename:
            uploads[val.filename] = blob
            uploads[Path(val.filename).name] = blob

    prepared_blobs: dict[str, dict[str, Any]] = {}
    blob_meta: dict[str, dict[str, Any]] = {}
    att_acks: list[dict[str, str]] = []
    for meta in (manifest.get("attachments") or []) + (manifest.get("unlinked_receipts") or []):
        rel = str(meta.get("path") or "")
        fname = Path(rel).name
        raw_blob = uploads.get(rel) or uploads.get(fname)
        if raw_blob is None or not fname:
            continue
        sha = str(meta.get("sha256") or hashlib.sha256(raw_blob).hexdigest())
        stored_blob, stored_mime = _compress_image(raw_blob, str(meta.get("mime_type") or "image/jpeg"))
        prepared_blobs[fname] = {
            "file_name": fname,
            "mime_type": stored_mime,
            "orig_size_bytes": len(raw_blob),
            "stored_size_bytes": len(stored_blob),
            "sha256": sha,
            "content": stored_blob,
        }
        blob_meta[fname] = {k: v for k, v in prepared_blobs[fname].items() if k != "content"}
        att_id = str(meta.get("attachment_id") or meta.get("receipt_id") or fname)
        att_acks.append({"record_id": att_id, "sha256": sha, "status": "inserted"})

    records_raw: list[tuple[dict[str, Any], str]] = []
    for meta in (manifest.get("requests") or []) + (manifest.get("records") or []):
        rel = str(meta.get("path") or "")
        fname = Path(rel).name
        blob = uploads.get(rel) or uploads.get(fname)
        if blob is None:
            continue
        sha = str(meta.get("sha256") or hashlib.sha256(blob).hexdigest())
        records_raw.append((json.loads(blob.decode("utf-8")), sha))

    record_acks: list[dict[str, str]] = []
    accepted_ids: list[str] = []
    with get_cursor("cto_household") as cur:
        linked_req: dict[str, str] = {}
        for raw_json, sha in records_raw:
            params, linked_names = _normalize_record(raw_json, blob_meta, source_app)
            cur.execute(INSERT_REQUEST_SQL, params)
            rec_id = params[0]
            for fname in linked_names:
                linked_req[fname] = rec_id
            accepted_ids.append(rec_id)
            record_acks.append({"record_id": rec_id, "sha256": sha, "status": "inserted"})

        for fname, binfo in prepared_blobs.items():
            req_id = linked_req.get(fname)
            if req_id is None:
                cur.execute(
                    "SELECT id FROM procurement.requests WHERE attachments @> %s::jsonb LIMIT 1",
                    (json.dumps([{"file_name": fname}]),),
                )
                row = cur.fetchone()
                req_id = str(row[0]) if row else None
            cur.execute(
                INSERT_BLOB_SQL,
                (
                    req_id, binfo["file_name"], binfo["mime_type"],
                    binfo["orig_size_bytes"], binfo["stored_size_bytes"],
                    binfo["sha256"], binfo["content"],
                ),
            )

    return {
        "ok": True,
        "project": project,
        "accepted_ids": accepted_ids,
        "data": {
            "records": record_acks + att_acks,
            "requests": record_acks,
            "attachments": att_acks,
        },
    }
