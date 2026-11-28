from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from careeros_application.adapters.oidc import OidcVerifier

ISSUER = "https://identity.example.invalid/realms/careeros"


class StaticKeys(jwt.PyJWKClient):
    def __init__(self, key: jwt.PyJWK) -> None:
        super().__init__("https://identity.example.invalid/keys")
        self._key = key

    def get_signing_key_from_jwt(self, token: str | bytes) -> jwt.PyJWK:
        return self._key


def test_accepts_only_issuer_audience_and_claims_from_verified_token() -> None:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key = jwt.PyJWK.from_json(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    verifier = OidcVerifier(StaticKeys(key), ISSUER, "careeros")
    now = datetime.now(UTC)
    claims = {
        "iss": ISSUER,
        "aud": "careeros",
        "sub": str(UUID(int=3)),
        "tenant_id": str(UUID(int=2)),
        "scope": "applications:read jobs:read",
        "iat": now,
        "exp": now + timedelta(minutes=10),
    }
    actor = verifier.verify(jwt.encode(claims, private, algorithm="RS256"))
    assert actor.account_id == UUID(int=3)
    assert actor.tenant_id == UUID(int=2)
    assert actor.scopes == {"applications:read", "jobs:read"}
    for change in (
        {"aud": "other-service"},
        {"iss": "https://other.example.invalid"},
        {"tenant_id": None},
        {"exp": now - timedelta(minutes=1)},
    ):
        with pytest.raises(ValueError, match="invalid bearer token"):
            verifier.verify(jwt.encode(claims | change, private, algorithm="RS256"))
    another_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(ValueError, match="invalid bearer token"):
        verifier.verify(jwt.encode(claims, another_key, algorithm="RS256"))
