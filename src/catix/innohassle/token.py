"""Checks a user's InNoHassle token (`Authorization: Bearer <JWT>`) against InNoHassle's public keys."""

import contextlib
import hashlib
import logging
import threading
import time

import httpx
import jwt

from catix.settings import settings

log = logging.getLogger(__name__)

ACCOUNTS_ISSUER = (settings.accounts_issuer or f"{str(settings.innohassle_api).rstrip('/')}/accounts/v0").rstrip("/")
JWKS_URL = f"{ACCOUNTS_ISSUER}/.well-known/jwks.json"
_keys = jwt.PyJWKClient(JWKS_URL, cache_keys=True, lifespan=3600)


def _decode(token: str, audience: str | None) -> dict | None:
    try:
        # InNoHassle's tokens name no key (no `kid`): try each of its signing keys.
        for key in _keys.get_signing_keys():
            with contextlib.suppress(jwt.InvalidSignatureError):
                return jwt.decode(token, key, algorithms=["RS256"], audience=audience)
    except jwt.PyJWTError:
        return None
    return None


def claims(token: str) -> dict | None:
    """The claims of a valid token (`uid`, `email`, `telegram_id`), or None for a bad one. (A token for one service, such as
    the Sport token, names its audience and is not one.)"""
    return _decode(token, None)


def sport_email(token: str) -> str | None:
    """The email of a valid InNoHassle Sport token (Accounts /tokens/generate-my-sport-token: audience `sport`, a day), or
    None for a bad or an expired one."""
    found = _decode(token, "sport")
    email = (found or {}).get("email")
    return email if isinstance(email, str) else None


# Sport tokens by sha256 of the OAuth access token they were exchanged for. In process memory on purpose:
# credentials stay out of Redis.
_sport_tokens: dict[str, tuple[str, float]] = {}
_sport_tokens_lock = threading.Lock()
_SPORT_TOKENS_MAX = 1000


def oauth_sport_token(access_token: str, expires_at: float) -> str | None:
    """The user's Sport token, got from Accounts for an OAuth access token (RFC 8693 token exchange), or None.
    Cached until the access token or the Sport token expires."""
    key = hashlib.sha256(access_token.encode()).hexdigest()
    with _sport_tokens_lock:
        cached = _sport_tokens.get(key)
    if cached is not None and cached[1] > time.time():
        return cached[0]
    try:
        response = httpx.post(
            f"{ACCOUNTS_ISSUER}/oauth/token",
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "subject_token": access_token,
                "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "audience": "sport",
            },
            timeout=10,
            follow_redirects=False,
        )
    except httpx.HTTPError as error:
        log.warning("Sport token exchange failed: %s", type(error).__name__)
        return None
    if not response.is_success:
        log.warning("Sport token exchange failed: %s", response.status_code)
        return None
    try:
        body = response.json()
    except ValueError:
        body = None
    sport_token = body.get("access_token") if isinstance(body, dict) else None
    if not isinstance(sport_token, str):
        log.warning("Sport token exchange failed: %s", "no access_token")
        return None
    expires_in = body.get("expires_in")
    lifetime = expires_in if isinstance(expires_in, int | float) and not isinstance(expires_in, bool) else 3600
    now = time.time()
    with _sport_tokens_lock:
        if len(_sport_tokens) >= _SPORT_TOKENS_MAX:
            for stale in [k for k, (_, until) in _sport_tokens.items() if until <= now]:
                del _sport_tokens[stale]
            if len(_sport_tokens) >= _SPORT_TOKENS_MAX:
                _sport_tokens.clear()
        _sport_tokens[key] = (sport_token, min(now + lifetime, expires_at) - 60)
    return sport_token
