"""Vérificateur JWT de référence (copie de rpg-platform/scripts/identity_reference.py, sans paquet partagé)."""
from __future__ import annotations

import re
from typing import Any
from uuid import UUID

import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

REQUIRED = ["iss", "aud", "sub", "iat", "nbf", "exp", "jti", "roles",
            "campaigns", "scope", "token_use"]
IDENT = re.compile(r"[a-z0-9]+(?:[_-][a-z0-9]+)*\Z")
SCOPE = re.compile(r"[a-z]+(?:-[a-z]+)*:[a-z_]+\Z")
SERVICE_NAMES = {"rules", "media", "characters", "codex", "gm-agents", "hub", "table"}


class InvalidIdentity(ValueError):
    """Safe generic error; never include the token or upstream exception."""


def validate_claims(claims: dict[str, Any]) -> None:
    use = claims.get("token_use")
    if use not in ("user", "service"):
        raise InvalidIdentity("Invalid identity")
    sub = claims.get("sub")
    prefix = "user/" if use == "user" else "service/"
    if not isinstance(sub, str) or not sub.startswith(prefix) or not IDENT.fullmatch(sub[len(prefix):]):
        raise InvalidIdentity("Invalid identity")
    if use == "service" and sub[len(prefix):] not in SERVICE_NAMES:
        raise InvalidIdentity("Invalid identity")
    for field in ("iat", "nbf", "exp"):
        if type(claims.get(field)) is not int:
            raise InvalidIdentity("Invalid identity")
    maximum = 900 if use == "user" else 300
    if not claims["iat"] <= claims["nbf"] < claims["exp"] <= claims["iat"] + maximum:
        raise InvalidIdentity("Invalid identity")
    jti = claims.get("jti")
    if not isinstance(jti, str) or str(UUID(jti)) != jti:
        raise InvalidIdentity("Invalid identity")
    roles, scopes, campaigns = claims.get("roles"), claims.get("scope"), claims.get("campaigns")
    if not isinstance(roles, list) or any(r not in ("user", "admin", "service") for r in roles):
        raise InvalidIdentity("Invalid identity")
    if not isinstance(scopes, list) or any(not isinstance(s, str) or not SCOPE.fullmatch(s) for s in scopes):
        raise InvalidIdentity("Invalid identity")
    if not isinstance(campaigns, dict) or any(
        not isinstance(k, str) or not k.startswith("campaign/") or not IDENT.fullmatch(k[9:])
        or not isinstance(v, str) or v not in ("gm", "player") for k, v in campaigns.items()
    ):
        raise InvalidIdentity("Invalid identity")
    if use == "service" and roles != ["service"]:
        raise InvalidIdentity("Invalid identity")
    if use == "user" and "service" in roles:
        raise InvalidIdentity("Invalid identity")
    if not isinstance(claims.get("iss"), str) or not isinstance(claims.get("aud"), str):
        raise InvalidIdentity("Invalid identity")
    audience = claims["aud"]
    if audience not in {"rpg-" + s for s in SERVICE_NAMES}:
        raise InvalidIdentity("Invalid identity")
    if any(not scope.startswith(audience[4:] + ":") for scope in scopes):
        raise InvalidIdentity("Invalid identity")


def verify_token(token: str, jwks: dict[str, Any], *, issuer: str,
                 audience: str, development: bool = False) -> dict[str, Any]:
    """Use JWKS obtained only from a configured trusted source, never token URLs."""
    try:
        if not development and issuer.startswith("urn:rpg:dev:"):
            raise InvalidIdentity("Invalid identity")
        if not isinstance(token, str) or len(token) > 16384:
            raise InvalidIdentity("Invalid identity")
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if header.get("alg") != "RS256" or header.get("typ") != "at+jwt":
            raise InvalidIdentity("Invalid identity")
        if any(k in header for k in ("jku", "x5u", "crit")):
            raise InvalidIdentity("Invalid identity")
        if not isinstance(kid, str) or not IDENT.fullmatch(kid) or len(kid) > 128:
            raise InvalidIdentity("Invalid identity")
        keys = jwks.get("keys")
        if not isinstance(keys, list) or not 1 <= len(keys) <= 8:
            raise InvalidIdentity("Invalid identity")
        matching = [k for k in keys if isinstance(k, dict) and k.get("kid") == kid]
        if len(matching) != 1:
            raise InvalidIdentity("Invalid identity")
        jwk = matching[0]
        if jwk.get("kty") != "RSA" or jwk.get("alg") != "RS256" or jwk.get("use") != "sig":
            raise InvalidIdentity("Invalid identity")
        if any(k in jwk for k in ("d", "p", "q", "dp", "dq", "qi")):
            raise InvalidIdentity("Invalid identity")
        key = jwt.PyJWK.from_dict(jwk).key
        if not isinstance(key, RSAPublicKey) or key.key_size < 2048:
            raise InvalidIdentity("Invalid identity")
        claims = jwt.decode(token, key, algorithms=["RS256"], issuer=issuer,
                            audience=audience, leeway=0, options={"require": REQUIRED})
        validate_claims(claims)
        return claims
    except (jwt.PyJWTError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise InvalidIdentity("Invalid identity") from None


def permits(claims: dict[str, Any] | None, *, action: str, owner_sub: str | None = None,
            campaign_id: str | None = None, public: bool = False) -> bool:
    """Read/write sheet/write game state; call only with verified claims."""
    if action not in ("read", "write", "state"):
        return False
    if public and action == "read" and campaign_id is None:
        return True
    if claims is None:
        return False
    # Service callers never gain human ownership rights; require a narrow scope
    # at the facade AND campaign membership here.
    role = claims["campaigns"].get(campaign_id) if campaign_id else None
    if claims["token_use"] == "service":
        return role == "gm" and action in ("read", "state")
    if owner_sub and claims["sub"] == owner_sub:
        return True
    if role == "gm":
        return action in ("read", "state")
    if role == "player" and public and action == "read":
        return True
    return False


def require_scope(claims: dict[str, Any], scope: str) -> None:
    if scope not in claims["scope"]:
        raise PermissionError("Forbidden")
