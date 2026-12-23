from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import datetime, timezone

PBKDF2_ITERATIONS = 600_000
LEGACY_PBKDF2_ITERATIONS = 200_000
PASSWORD_HASH_PREFIX = "pbkdf2_sha256"
# 格式合法的虚拟哈希：用于用户不存在时的等耗时 PBKDF2 校验，防止计时枚举。
_DUMMY_PASSWORD_HASH = (
    f"{PASSWORD_HASH_PREFIX}${PBKDF2_ITERATIONS}${'00' * 32}${'00' * 32}"
)


def hash_password(password: str) -> str:
    salt = os.urandom(32)
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"{PASSWORD_HASH_PREFIX}${PBKDF2_ITERATIONS}${salt.hex()}${key.hex()}"


def _verify_pbkdf2(password: str, salt_hex: str, key_hex: str, iterations: int) -> bool:
    try:
        salt = bytes.fromhex(salt_hex)
        key = bytes.fromhex(key_hex)
        if not salt or not key:
            return False
        new_key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(new_key, key)
    except (ValueError, TypeError, OverflowError, AttributeError):
        return False


def verify_password(password: str, stored: str) -> bool:
    if not isinstance(password, str) or not isinstance(stored, str):
        return False
    if stored.startswith(f"{PASSWORD_HASH_PREFIX}$"):
        try:
            scheme, iterations_raw, salt_hex, key_hex = stored.split("$")
        except ValueError:
            return False
        if scheme != PASSWORD_HASH_PREFIX:
            return False
        try:
            iterations = int(iterations_raw)
        except ValueError:
            return False
        if iterations <= 0 or iterations > 5_000_000:
            return False
        return _verify_pbkdf2(password, salt_hex, key_hex, iterations)
    # 向后兼容旧格式：pbkdf2:<salt_hex>:<hash_hex>（200,000 次迭代）。
    if stored.startswith("pbkdf2:"):
        try:
            scheme, salt_hex, key_hex = stored.split(":")
        except ValueError:
            return False
        if scheme != "pbkdf2":
            return False
        return _verify_pbkdf2(password, salt_hex, key_hex, LEGACY_PBKDF2_ITERATIONS)
    return False


def dummy_verify_password(password: str) -> bool:
    """对不存在的用户执行一次同等代价的校验，降低登录计时枚举风险。"""
    return verify_password(password, _DUMMY_PASSWORD_HASH)


def generate_token() -> str:
    return secrets.token_hex(32)


def hash_token(token: str) -> str:
    """sessions 表只保存 token 的 SHA-256 摘要。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
