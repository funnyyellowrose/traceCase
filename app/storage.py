"""Persist stable artifact references; authorization and S3 signing happen on access.

Local references retain /artifacts paths for compatibility, served by guarded routes.
"""

from __future__ import annotations

import asyncio
from contextlib import closing

from app.config import get_settings
from app.telemetry import traced


def _upload_sync(local_path: str, key: str) -> str:
    from app.artifacts import save_local, s3_client, valid_key

    s = get_settings()
    valid_key(key)
    if not s.s3_endpoint:
        save_local(local_path, key)
        return f"/artifacts/{key}"
    with closing(s3_client()) as client:
        client.upload_file(local_path, s.s3_bucket, key)
    return f"s3://{s.s3_bucket}/{key}"


@traced("artifact_upload")
async def upload(local_path: str, key: str) -> str:
    return await asyncio.to_thread(_upload_sync, local_path, key)
