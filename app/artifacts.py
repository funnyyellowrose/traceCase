"""B13 owner-bound artifact references and authenticated local/S3 delivery."""
from __future__ import annotations

import asyncio
import errno
import os
import re
import shutil
import stat
from dataclasses import dataclass
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from fastapi import HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import select

from app.config import get_settings
from app.models import RunAttempt, RunResult

PRIVATE_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                   "Content-Security-Policy": "default-src 'none'; sandbox", "Referrer-Policy": "no-referrer"}


def valid_key(key):
    if not isinstance(key, str) or not key or len(key) > 1500:
        raise ValueError("Invalid artifact key")
    if any(c in key for c in "\\%?#") or any(ord(c) < 32 or ord(c) == 127 for c in key):
        raise ValueError("Invalid artifact key")
    if any(p in {"", ".", ".."} for p in key.split("/")):
        raise ValueError("Invalid artifact key")
    if not re.fullmatch(r"runs/[1-9][0-9]*/.+", key):
        raise ValueError("Artifact key must belong to a result")
    if int(key.split("/")[1]) > 2**63-1:
        raise ValueError("Invalid result identity")
    return key


@dataclass(frozen=True)
class Reference:
    backend: str
    key: str


def reference(value):
    """Never follow a persisted URL. Recover only keys for explicitly configured storage."""
    if not isinstance(value, str):
        return None
    cfg = get_settings()
    try:
        url = urlsplit(value)
        if value.startswith("/artifacts/") and not url.query and not url.fragment:
            return Reference("local", valid_key(unquote(url.path[len("/artifacts/"):])))
        if url.scheme == "s3" and url.netloc == cfg.s3_bucket and cfg.s3_endpoint and not url.query and not url.fragment:
            return Reference("s3", valid_key(unquote(url.path.lstrip("/"))))
        if url.scheme not in {"http", "https"} or url.username or url.password or not cfg.s3_endpoint:
            return None
        endpoint = urlsplit(cfg.s3_endpoint)
        if endpoint.username or endpoint.password or url.scheme != endpoint.scheme:
            return None
        path = unquote(url.path)
        prefix = endpoint.path.rstrip("/")+"/"+cfg.s3_bucket+"/"
        if url.netloc == endpoint.netloc and path.startswith(prefix):
            return Reference("s3", valid_key(path[len(prefix):]))
        # Older boto3 deployments may use virtual-hosted rather than path-style URLs.
        if url.netloc == cfg.s3_bucket+"."+endpoint.netloc and path.startswith(endpoint.path.rstrip("/")+"/"):
            return Reference("s3", valid_key(path[len(endpoint.path.rstrip("/"))+1:]))
    except ValueError:
        pass
    return None


def owned_reference(value, result_id, attempt_id=None):
    ref = reference(value)
    prefix = f"runs/{result_id}/" if attempt_id is None else f"runs/{result_id}/attempts/{attempt_id}/"
    return ref if ref and ref.key.startswith(prefix) else None


def present(row):
    is_attempt = isinstance(row, RunAttempt)
    result_id = row.result_id if is_attempt else row.id
    attempt_id = row.id if is_attempt else None
    base = f"/api/attempts/{row.id}" if is_attempt else f"/api/results/{row.id}"
    warnings = []
    def link(value, path):
        if not value:
            return None
        if owned_reference(value, result_id, attempt_id) is None:
            if "ARTIFACT_REFERENCE_UNRESOLVED" not in warnings:
                warnings.append("ARTIFACT_REFERENCE_UNRESOLVED")
            return None
        return base+path
    diagnostics = []
    for index, original in enumerate(row.diagnostics or []):
        step = dict(original)
        step["screenshot"] = link(step.get("screenshot"), f"/screenshots/{index}")
        diagnostics.append(step)
    video = owned_reference(row.video_url, result_id, attempt_id)
    terminal = dict(getattr(row, "terminal_evidence", None) or {}) or None
    if terminal and "screenshot_url" in terminal:
        terminal["screenshot_url"] = link(terminal.get("screenshot_url"), "/terminal-screenshot")
    return {"video_url": link(row.video_url, "/video"), "trace_url": link(row.trace_url, "/trace"),
            "terminal_evidence": terminal,
            "video_mime": content_info(video.key)[0] if video else None,
            "diagnostics": diagnostics, "artifact_warnings": warnings}


def safe_open(key):
    """Open by dirfd with no symlink traversal; callers receive the already checked inode."""
    valid_key(key)
    if not hasattr(os, "O_NOFOLLOW") or not Path("/proc/self/fd").is_dir():
        raise HTTPException(503, "Local artifact delivery requires POSIX /proc file descriptors")
    root = Path(get_settings().artifact_dir).resolve()
    current = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        parts = key.split("/")
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            os.close(fd)
            raise FileNotFoundError(errno.ENOENT, "Not a regular file")
        return fd
    finally:
        os.close(current)


def save_local(source, key):
    valid_key(key)
    root = Path(get_settings().artifact_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    current = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        parts = key.split("/")
        for part in parts[:-1]:
            try:
                os.mkdir(part, mode=0o700, dir_fd=current)
            except FileExistsError:
                pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = child
        fd = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     mode=0o600, dir_fd=current)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Artifact destination is not a regular file")
            os.ftruncate(fd, 0)
            with open(source, "rb") as src, os.fdopen(fd, "wb", closefd=False) as dest:
                shutil.copyfileobj(src, dest)
        finally:
            os.close(fd)
    finally:
        os.close(current)


class OpenFileResponse(FileResponse):
    def __init__(self, fd, **kwargs):
        self.fd = fd
        super().__init__(f"/proc/self/fd/{fd}", stat_result=os.fstat(fd), **kwargs)

    async def __call__(self, scope, receive, send):
        # pathsend could defer opening until after this response closes the descriptor.
        scope = {**scope, "extensions": {k: v for k, v in scope.get("extensions", {}).items()
                                         if k != "http.response.pathsend"}}
        try:
            await super().__call__(scope, receive, send)
        finally:
            os.close(self.fd)


def content_info(key):
    suffix = Path(key).suffix.lower()
    media = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
             ".mp4": "video/mp4", ".webm": "video/webm"}.get(suffix)
    return (media or "application/octet-stream", "inline" if media else "attachment")


def s3_client():
    import boto3
    from botocore.config import Config

    cfg = get_settings()
    return boto3.client("s3", endpoint_url=cfg.s3_endpoint, aws_access_key_id=cfg.s3_access_key,
        aws_secret_access_key=cfg.s3_secret_key, region_name=cfg.s3_region,
        config=Config(signature_version="s3v4", retries={"max_attempts": 1},
                      connect_timeout=3, read_timeout=10, s3={"addressing_style": "path"}))


def sign(ref, method):
    cfg = get_settings()
    media, disposition = content_info(ref.key)
    disposition += "; filename*=UTF-8''"+quote(Path(ref.key).name, safe="")
    with closing(s3_client()) as client:
        return client.generate_presigned_url("get_object", Params={"Bucket": cfg.s3_bucket,
            "Key": ref.key, "ResponseContentType": media, "ResponseCacheControl": "private, no-store",
            "ResponseContentDisposition": disposition}, ExpiresIn=cfg.artifact_signed_url_ttl_s, HttpMethod=method)


async def deliver(ref, request):
    if ref.backend == "s3":
        try:
            url = await asyncio.to_thread(sign, ref, request.method)
        except Exception:
            raise HTTPException(503, "Artifact signing unavailable") from None
        return RedirectResponse(url, status_code=307, headers=PRIVATE_HEADERS)
    try:
        fd = safe_open(ref.key)
    except ValueError:
        raise HTTPException(404, "Artifact not found") from None
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EACCES}:
            raise HTTPException(404, "Artifact not found") from None
        raise HTTPException(503, "Artifact storage unavailable") from None
    media, disposition = content_info(ref.key)
    try:
        return OpenFileResponse(fd, media_type=media, filename=Path(ref.key).name,
                                content_disposition_type=disposition, headers=PRIVATE_HEADERS)
    except BaseException:
        os.close(fd)
        raise


async def authorized_row(session, request, identity, *, is_attempt=False):
    from app.api import _project_access

    if identity < 1 or identity > 2**63-1:
        raise HTTPException(404, "Artifact owner not found")
    row = await session.get(RunAttempt if is_attempt else RunResult, identity)
    result = await session.get(RunResult, row.result_id) if row and is_attempt else row
    from app.models import Run

    run = await session.get(Run, result.run_id) if result else None
    if run is None:
        raise HTTPException(404, "Artifact owner not found")
    await _project_access(request, run.project_id, "viewer")
    return row, result.id


def selected_reference(row, result_id, kind, index=None):
    if kind == "terminal_screenshot":
        value = (getattr(row, "terminal_evidence", None) or {}).get("screenshot_url")
    elif kind == "screenshot":
        steps = row.diagnostics or []
        value = steps[index].get("screenshot") if index is not None and 0 <= index < len(steps) else None
    else:
        value = getattr(row, kind+"_url")
    ref = owned_reference(value, result_id, row.id if isinstance(row, RunAttempt) else None)
    if ref is None:
        raise HTTPException(404, "Artifact reference unavailable")
    return ref


async def legacy_reference(session, key, request):
    try:
        valid_key(key)
    except ValueError:
        raise HTTPException(404, "Artifact not found") from None
    identity = int(key.split("/")[1])
    row, result_id = await authorized_row(session, request, identity)
    candidates = [row, *(await session.scalars(select(RunAttempt).where(RunAttempt.result_id == result_id))).all()]
    for candidate in candidates:
        values = [candidate.video_url, candidate.trace_url,
                  (getattr(candidate, "terminal_evidence", None) or {}).get("screenshot_url"),
                  *(step.get("screenshot") for step in candidate.diagnostics or [])]
        for value in values:
            ref = owned_reference(value, result_id, candidate.id if isinstance(candidate, RunAttempt) else None)
            if ref and ref.key == key:
                return ref
    raise HTTPException(404, "Artifact reference unavailable")
