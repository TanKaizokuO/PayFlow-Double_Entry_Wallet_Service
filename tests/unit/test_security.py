import jwt
import pytest

from payflow.core.config import get_settings
from payflow.core.errors import AppError, ErrorCode
from payflow.core.security import decode_token, encode_token, hash_password, verify_password


def test_password_hash_round_trip() -> None:
    hashed = hash_password("correct-horse")
    assert hashed.startswith("$argon2id$")
    assert verify_password("correct-horse", hashed)
    assert not verify_password("wrong-horse", hashed)
    assert not verify_password("correct-horse", "not-a-hash")


def test_token_round_trip() -> None:
    token = encode_token("user-1", "admin", "refresh", 60, jti="j-1")
    claims = decode_token(token, "refresh")
    assert (claims["sub"], claims["role"], claims["jti"]) == ("user-1", "admin", "j-1")


def _code(token: str, expected_type: str = "access") -> ErrorCode:
    with pytest.raises(AppError) as caught:
        decode_token(token, expected_type)
    return caught.value.code


def test_expired_token() -> None:
    token = encode_token("u", "customer", "access", -1)
    assert _code(token) is ErrorCode.AUTH_TOKEN_EXPIRED


def test_refresh_token_is_not_an_access_token() -> None:
    token = encode_token("u", "customer", "refresh", 60)
    assert _code(token) is ErrorCode.AUTH_TOKEN_INVALID


@pytest.mark.parametrize(
    ("key", "algorithm"),
    [("another-secret-0123456789-0123456789", "HS256"), (None, "none")],
)
def test_forged_token_is_rejected(key: str | None, algorithm: str) -> None:
    genuine = encode_token("u", "customer", "access", 60)
    claims = jwt.decode(
        genuine, get_settings().jwt_secret, algorithms=["HS256"], options={"verify_exp": False}
    )
    forged = jwt.encode({**claims, "role": "admin"}, key, algorithm=algorithm)
    assert _code(forged) is ErrorCode.AUTH_TOKEN_INVALID
