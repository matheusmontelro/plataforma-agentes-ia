import hmac
import os
from typing import Any


WAHA_WEBHOOK_TOKEN_HEADER = "X-Agentive-WAHA-Token"
WAHA_WEBHOOK_SECRET_ENV = "WAHA_WEBHOOK_SECRET"
WAHA_WEBHOOK_SECRET_MIN_LENGTH = 32


class WahaWebhookSecurityConfigurationError(RuntimeError):
    """Raised when the private WAHA callback secret is unavailable."""


def require_waha_webhook_secret() -> str:
    secret = str(os.getenv(WAHA_WEBHOOK_SECRET_ENV) or "").strip()
    if len(secret) < WAHA_WEBHOOK_SECRET_MIN_LENGTH:
        raise WahaWebhookSecurityConfigurationError(
            f"{WAHA_WEBHOOK_SECRET_ENV} must contain at least "
            f"{WAHA_WEBHOOK_SECRET_MIN_LENGTH} characters"
        )
    return secret


def is_valid_waha_webhook_token(received: Any) -> bool:
    try:
        expected = require_waha_webhook_secret()
    except WahaWebhookSecurityConfigurationError:
        raise
    candidate = str(received or "")
    return hmac.compare_digest(
        candidate.encode("utf-8"),
        expected.encode("utf-8"),
    )


def waha_webhook_custom_headers() -> list[dict[str, str]]:
    return [
        {
            "name": WAHA_WEBHOOK_TOKEN_HEADER,
            "value": require_waha_webhook_secret(),
        }
    ]
