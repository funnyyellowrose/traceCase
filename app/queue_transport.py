"""Celery transport configuration shared by the legacy and delivery applications."""
from urllib.parse import unquote, urlsplit


def check_amqp_url(value, *, production=False):
    from app.deployment import strong_secret
    parts = urlsplit(value)
    if (parts.scheme not in {"amqp", "amqps"} or not parts.hostname or parts.port == 0
            or not parts.username or not parts.password or not parts.path.strip("/")
            or unquote(parts.path) == "//" or parts.fragment or parts.query):
        raise ValueError("AMQP_REQUIRES_CREDENTIALS_HOST_AND_NAMED_VHOST")
    if production and (unquote(parts.username) == "guest" or not strong_secret(unquote(parts.password), 16)):
        raise ValueError("AMQP_PRODUCTION_CREDENTIALS_REQUIRED")


def transport_options(amqp, timeout, *, visibility_timeout=None):
    if amqp:
        return {"confirm_publish": True}
    options = {"socket_timeout": timeout, "socket_connect_timeout": timeout}
    if visibility_timeout is not None:
        options["visibility_timeout"] = visibility_timeout
    return options
