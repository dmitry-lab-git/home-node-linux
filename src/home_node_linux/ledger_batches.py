from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import APIRouter, File, Form, UploadFile
from fastapi.responses import JSONResponse

from db import get_cursor

from .config import settings

router = APIRouter()

PROJECT_VAULT_PROFILES: dict[str, str] = {
    "household": "ledger_android",
}


def _ok(data: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"ok": True, "data": data, "error": None},
    )


def _err(code: str, message: str, status_code: int) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"ok": False, "data": None, "error": {"code": code, "message": message}},
    )


def _sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _receipt_target(receipt_id: UUID, ext: str) -> Path:
    base = Path(os.getenv("HOME_NODE_RECEIPTS_DIR", "/var/lib/home-node-linux/receipts"))
    base.mkdir(parents=True, exist_ok=True)
    safe_ext = "".join(ch for ch in ext.lower() if ch.isalnum())[:10] or "bin"
    return base / f"{receipt_id}.{safe_ext}"


def _write_atomic(target: Path, raw: bytes) -> None:
    tmp = target.with_name(f".{target.name}.tmp")
    tmp.write_bytes(raw)
    tmp.replace(target)


def _upsert_draft(
    cur: Any,
    batch_id: str,
    source_app: str,
    source_device: str,
    draft_id: UUID,
    sha256: str,
    payload: dict[str, Any],
) -> str:
    cur.execute(
        """
        INSERT INTO processing.mobile_pre_staging
            (batch_id, source_app, source_device, draft_id, payload_sha256, payload)
        VALUES (%s, %s, %s, %s, %s, %s::jsonb)
        ON CONFLICT (draft_id) DO NOTHING
        RETURNING id
        """,
        (batch_id, source_app, source_device, str(draft_id), sha256, json.dumps(payload)),
    )
    if cur.fetchone() is not None:
        return "inserted"

    cur.execute(
        "SELECT payload_sha256 FROM processing.mobile_pre_staging WHERE draft_id = %s",
        (str(draft_id),),
    )
    existing_sha = cur.fetchone()[0]
    return "duplicate" if existing_sha == sha256 else "conflict"


def _upsert_receipt(
    cur: Any,
    batch_id: str,
    source_app: str,
    source_device: str,
    receipt_id: UUID,
    sha256: str,
    mime_type: str,
    storage_path: str,
    size_bytes: int,
) -> str:
    cur.execute(
        """
        INSERT INTO processing.mobile_receipt_staging
            (batch_id, source_app, source_device, receipt_id, payload_sha256,
             mime_type, storage_path, size_bytes)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (receipt_id) DO NOTHING
        RETURNING id
        """,
        (
            batch_id,
            source_app,
            source_device,
            str(receipt_id),
            sha256,
            mime_type,
            storage_path,
            size_bytes,
        ),
    )
    if cur.fetchone() is not None:
        return "inserted"

    cur.execute(
        "SELECT payload_sha256 FROM processing.mobile_receipt_staging WHERE receipt_id = %s",
        (str(receipt_id),),
    )
    existing_sha = cur.fetchone()[0]
    return "duplicate" if existing_sha == sha256 else "conflict"


@router.post("/api/v1/projects/{project}/ledger/batches")
def ingest_ledger_batch(
    project: str,
    manifest: str = Form(...),
    files: list[UploadFile] = File(default=[]),
) -> JSONResponse:
    if project not in settings.allowed_projects:
        return _err("PROJECT_NOT_ALLOWED", f"Project '{project}' is not allowed", 404)

    try:
        manifest_obj = json.loads(manifest)
        batch_id = str(manifest_obj["batch_id"])
        source_app = str(manifest_obj["source_app"])
        source_device = str(manifest_obj["source_device"])
    except Exception as exc:
        return _err("INVALID_MANIFEST", str(exc), 400)

    uploads = {(u.filename or ""): u.file.read() for u in files}
    draft_results: list[dict[str, str]] = []
    receipt_results: list[dict[str, str]] = []
    pending_writes: list[tuple[Path, bytes]] = []
    vault_project = PROJECT_VAULT_PROFILES.get(project, project)

    with get_cursor(vault_project) as cur:
        for item in manifest_obj.get("drafts", []):
            raw_id = str(item.get("draft_id", ""))
            expected_sha = str(item.get("sha256", "")).lower()
            try:
                draft_id = UUID(raw_id)
            except ValueError:
                draft_results.append({"draft_id": raw_id, "sha256": expected_sha, "status": "rejected"})
                continue
            raw = uploads.get(str(item.get("path", "")))
            if raw is None or _sha256_hex(raw) != expected_sha:
                draft_results.append({"draft_id": str(draft_id), "sha256": expected_sha, "status": "rejected"})
                continue
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                draft_results.append({"draft_id": str(draft_id), "sha256": expected_sha, "status": "rejected"})
                continue
            status = _upsert_draft(cur, batch_id, source_app, source_device, draft_id, expected_sha, payload)
            draft_results.append({"draft_id": str(draft_id), "sha256": expected_sha, "status": status})

        for item in manifest_obj.get("unlinked_receipts", []):
            raw_id = str(item.get("receipt_id", ""))
            expected_sha = str(item.get("sha256", "")).lower()
            try:
                receipt_id = UUID(raw_id)
            except ValueError:
                receipt_results.append({"receipt_id": raw_id, "sha256": expected_sha, "status": "rejected"})
                continue
            path_str = str(item.get("path", ""))
            raw = uploads.get(path_str)
            if raw is None or _sha256_hex(raw) != expected_sha:
                receipt_results.append({"receipt_id": str(receipt_id), "sha256": expected_sha, "status": "rejected"})
                continue
            target = _receipt_target(receipt_id, Path(path_str).suffix.lstrip("."))
            status = _upsert_receipt(
                cur, batch_id, source_app, source_device, receipt_id, expected_sha,
                str(item.get("mime_type", "application/octet-stream")), str(target), len(raw),
            )
            if status == "inserted":
                pending_writes.append((target, raw))
            receipt_results.append({"receipt_id": str(receipt_id), "sha256": expected_sha, "status": status})

    for target, raw in pending_writes:
        _write_atomic(target, raw)

    return _ok({"batch_id": batch_id, "drafts": draft_results, "unlinked_receipts": receipt_results})
