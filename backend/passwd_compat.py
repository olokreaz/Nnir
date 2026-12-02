"""Пароли и токены в формате, совместимом с Go-версией data.

Хеш: pbkdf2-sha256, 100 000 итераций, соль 8 байт, результат «hex(соль)$hex(хеш)».
Именно так лежат пароли существующих пользователей в nnir_core, поэтому мозг
обязан считать то же самое — иначе после переезда авторизации никто не войдёт.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

ITERATIONS = 100_000
SALT_BYTES = 8
KEY_BYTES = 32

# Тот же набор, что в Go-версии (pickColor): цвет аватара детерминирован от имени.
PALETTE = ("#ff4d8d", "#b14cff", "#ff2e63", "#7c6cff", "#ff9f45", "#3ddc97")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS, KEY_BYTES)
    return salt.hex() + "$" + digest.hex()


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS, KEY_BYTES)
    return hmac.compare_digest(digest.hex(), digest_hex)


def random_token(prefix: str, nbytes: int) -> str:
    return prefix + secrets.token_hex(nbytes)


def pick_color(name: str) -> str:
    h = sum(ord(ch) for ch in name)
    return PALETTE[(h % 997) % len(PALETTE)]
