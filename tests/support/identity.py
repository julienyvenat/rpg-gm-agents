"""Émetteur JWT de test (RS256, issuer de développement) : même forme que le hub, clé jetable."""
import base64
import json
import time
import uuid

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

ISSUER = "urn:rpg:dev:local"


def _b64(n: int) -> str:
    return base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()


class TestIssuer:
    __test__ = False

    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = str(uuid.uuid4())
        nums = self.key.public_key().public_numbers()
        self.jwks = {"keys": [{"kty": "RSA", "alg": "RS256", "use": "sig", "kid": self.kid, "n": _b64(nums.n), "e": _b64(nums.e)}]}

    def write_jwks(self, path) -> str:
        path.write_text(json.dumps(self.jwks))
        return str(path)

    def mint(self, sub="user/mj", campaigns=None, scope=("gm-agents:turn",), aud="rpg-gm-agents", use="user",
             ttl=300, iss=ISSUER, **over) -> str:
        now = int(time.time())
        claims = {"iss": iss, "aud": aud, "sub": sub, "iat": now, "nbf": now, "exp": now + ttl, "jti": str(uuid.uuid4()),
                  "roles": ["service"] if use == "service" else ["user"], "campaigns": campaigns or {},
                  "scope": list(scope), "token_use": use}
        claims.update(over)
        return jwt.encode(claims, self.key, algorithm="RS256", headers={"typ": "at+jwt", "kid": self.kid})
