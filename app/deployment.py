"""B16 production preflight. Diagnostics name settings, never their values."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import unquote, urlsplit


class DeploymentError(ValueError):
    def __init__(self, *issues):
        self.issues = tuple(issues)
        super().__init__("Production configuration rejected: " + ", ".join(issues))


def https_url(value, *, origin_only=False):
    try:
        parts = urlsplit(value)
        return bool(parts.scheme == "https" and parts.hostname and parts.port != 0
                    and parts.username is None and parts.password is None
                    and not parts.query and not parts.fragment
                    and not any(c.isspace() for c in value)
                    and (not origin_only or parts.path in ("", "/")))
    except (TypeError, ValueError):
        return False


def strong_secret(value, minimum=32):
    lower = value.lower()
    return (len(value) >= minimum and len(set(value)) >= 10
            and not any(word in lower for word in ("changeme", "change-me", "replace-me", "insecure-secret", "your-secret")))


def validate_model(settings, base_url, api_key, model):
    if settings.app_env != "production":
        return
    issues = []
    if not https_url(base_url):
        issues.append("GATEWAY_BASE_URL_HTTPS_REQUIRED")
    if not api_key or api_key.lower() in ("changeme", "your-api-key", "replace-me"):
        issues.append("GATEWAY_API_KEY_REQUIRED")
    if not model.strip():
        issues.append("GATEWAY_MODEL_REQUIRED")
    if issues:
        raise DeploymentError(*issues)


def validate_configuration(settings):
    if settings.app_env != "production":
        return
    from cryptography.fernet import Fernet
    from sqlalchemy.engine import make_url

    issues = []
    if not settings.auth_enabled:
        issues.append("AUTH_ENABLED_REQUIRED")
    if settings.shared_workspace:
        issues.append("SHARED_WORKSPACE_MUST_BE_FALSE")
    if not strong_secret(settings.jwt_secret):
        issues.append("JWT_SECRET_STRONG_REQUIRED")
    try:
        Fernet(settings.secret_key.encode())
    except (ValueError, TypeError):
        issues.append("TRACECASE_SECRET_KEY_VALID_REQUIRED")
    if settings.secret_key and settings.jwt_secret == settings.secret_key:
        issues.append("JWT_AND_CREDENTIAL_KEYS_MUST_DIFFER")
    if not https_url(settings.public_base_url, origin_only=True):
        issues.append("PUBLIC_BASE_URL_HTTPS_ORIGIN_REQUIRED")
    if any(not https_url(url, origin_only=True) for url in settings.cors_allowed_origins):
        issues.append("CORS_ALLOWED_ORIGINS_EXACT_HTTPS_REQUIRED")
    if settings.browser_network_mode != "enforce":
        issues.append("BROWSER_NETWORK_MODE_ENFORCE_REQUIRED")
    if not settings.gateway_verify_ssl:
        issues.append("GATEWAY_VERIFY_SSL_REQUIRED")
    if not https_url(settings.gateway_base_url):
        issues.append("GATEWAY_BASE_URL_HTTPS_REQUIRED")
    if settings.enable_gitlab and (not settings.gitlab_verify_ssl or not https_url(settings.gitlab_base_url)):
        issues.append("GITLAB_TLS_REQUIRED")
    if settings.enable_feishu and not https_url(settings.feishu_api_base):
        issues.append("FEISHU_API_BASE_HTTPS_REQUIRED")
    if settings.email_host_password and not (settings.email_use_ssl or settings.email_use_tls):
        issues.append("EMAIL_TLS_REQUIRED")
    if settings.email_use_ssl and settings.email_use_tls:
        issues.append("EMAIL_TLS_MODES_CONFLICT")
    if bool(settings.admin_email) != bool(settings.admin_password):
        issues.append("ADMIN_EMAIL_AND_PASSWORD_PAIR_REQUIRED")
    if settings.admin_password and (not 16 <= len(settings.admin_password.encode()) <= 72
                                    or not strong_secret(settings.admin_password, 16)):
        issues.append("ADMIN_PASSWORD_STRONG_16_TO_72_BYTES_REQUIRED")
    if settings.admin_email and ("@" not in settings.admin_email or any(c.isspace() for c in settings.admin_email)):
        issues.append("ADMIN_EMAIL_INVALID")
    try:
        database = make_url(settings.database_url)
        if database.drivername == "sqlite+aiosqlite":
            if not database.database or not Path(database.database).is_absolute():
                issues.append("DATABASE_URL_ABSOLUTE_SQLITE_PATH_REQUIRED")
        elif database.drivername == "postgresql+asyncpg":
            if not database.host or not database.database or not database.username or not strong_secret(database.password or "", 16):
                issues.append("DATABASE_URL_EXPLICIT_CREDENTIALS_REQUIRED")
        else:
            issues.append("DATABASE_URL_ASYNC_DRIVER_REQUIRED")
    except Exception:
        issues.append("DATABASE_URL_INVALID")
    for field in ("redis_url", "task_result_redis_url", "account_lease_redis_url"):
        value = getattr(settings, field)
        if not value:
            continue
        try:
            broker = urlsplit(value)
            if broker.scheme not in ("redis", "rediss") or not broker.hostname or not strong_secret(unquote(broker.password or ""), 16):
                issues.append(field.upper() + "_AUTH_REQUIRED")
        except ValueError:
            issues.append(field.upper() + "_INVALID")
    if settings.s3_endpoint and not https_url(settings.s3_endpoint):
        issues.append("S3_ENDPOINT_HTTPS_REQUIRED")
    if bool(settings.s3_access_key) != bool(settings.s3_secret_key):
        issues.append("S3_CREDENTIAL_PAIR_REQUIRED")
    if not Path(settings.artifact_dir).is_absolute():
        issues.append("ARTIFACT_DIR_ABSOLUTE_REQUIRED")
    if settings.web_dist:
        root = Path(settings.web_dist)
        if not root.is_absolute() or not (root / "index.html").is_file():
            issues.append("WEB_DIST_BUILD_REQUIRED")
    if issues:
        raise DeploymentError(*issues)


def cors_origins(settings):
    if settings.app_env == "production":
        return sorted(set([settings.public_base_url.rstrip("/"), *settings.cors_allowed_origins]))
    return settings.cors_allowed_origins or ["*"]


async def verify_database(settings):
    """Read-only revision/model/bootstrap checks. Never create or stamp tables."""
    from alembic.script import ScriptDirectory
    from sqlalchemy import func, inspect, select, text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool
    from app.models import User

    if settings.app_env != "production":
        return
    engine = None
    try:
        from sqlalchemy.engine import make_url

        database = make_url(settings.database_url)
        if database.drivername == "sqlite+aiosqlite" and not Path(database.database).is_file():
            raise DeploymentError("DATABASE_MIGRATION_REQUIRED")
        heads = set(ScriptDirectory(str(Path(__file__).resolve().parent.parent / "alembic")).get_heads())
        engine = create_async_engine(settings.database_url, poolclass=NullPool)
        async with asyncio.timeout(10), engine.connect() as connection:
            if not await connection.run_sync(lambda sync: inspect(sync).has_table("alembic_version")):
                raise DeploymentError("DATABASE_MIGRATION_REQUIRED")
            revisions = set((await connection.execute(text("SELECT version_num FROM alembic_version"))).scalars())
            if not heads or revisions != heads:
                raise DeploymentError("DATABASE_REVISION_MISMATCH")
            admin = (await connection.execute(select(User.id).where(User.is_admin == True, User.is_active == True).limit(1))).first()
            count = (await connection.execute(select(func.count()).select_from(User))).scalar_one()
            if admin is None and (count or not (settings.admin_email and settings.admin_password)):
                raise DeploymentError("BOOTSTRAP_ADMIN_REQUIRED")
            from app.models import AppSetting

            rows = (await connection.execute(select(AppSetting.key, AppSetting.value, AppSetting.secret).where(
                AppSetting.key.in_(("llm_base_url", "llm_api_key", "llm_model"))))).all()
            try:
                from cryptography.fernet import Fernet

                values = {key: Fernet(settings.secret_key.encode()).decrypt(value.encode()).decode()
                          if secret and value else value for key, value, secret in rows}
            except Exception:
                raise DeploymentError("MODEL_SETTINGS_UNREADABLE") from None
            validate_model(settings, values.get("llm_base_url") or settings.gateway_base_url,
                values.get("llm_api_key") or settings.gateway_api_key, values.get("llm_model") or settings.gateway_model)
    except DeploymentError:
        raise
    except Exception:
        raise DeploymentError("DATABASE_PREFLIGHT_UNAVAILABLE") from None
    finally:
        if engine is not None:
            await engine.dispose()


def main():
    import argparse
    from pydantic import ValidationError
    from app.config import get_settings

    parser = argparse.ArgumentParser(description="Check configuration without exposing setting values")
    parser.add_argument("--database", action="store_true", help="also check migrated database, model settings and admin bootstrap")
    args = parser.parse_args()
    try:
        settings = get_settings()
        validate_configuration(settings)
        if args.database:
            asyncio.run(verify_database(settings))
    except DeploymentError as exc:
        print(json.dumps({"status": "rejected", "checks": exc.issues}))
        raise SystemExit(1) from None
    except ValidationError as exc:
        codes = []
        for error in exc.errors(include_input=False, include_url=False):
            cause = error.get("ctx", {}).get("error")
            codes.extend(cause.issues if isinstance(cause, DeploymentError) else ["SETTINGS_INVALID"])
        print(json.dumps({"status": "rejected", "checks": sorted(set(codes))}))
        raise SystemExit(1) from None
    print(json.dumps({"status": "ok", "environment": settings.app_env,
                      "database_checked": args.database and settings.app_env == "production"}))


if __name__ == "__main__":
    main()
