"""Сброс пароля пользователя (или выдача прав админа) без доступа к веб-интерфейсу.

Зачем: если пароль забыт, а аккаунт нужен — правим хеш прямо в БД тем же
pbkdf2-алгоритмом, что использует app.py (salt$pbkdf2_sha256, 100k итераций).

Запуск внутри контейнера (пароль вводится скрыто, в историю не попадает):

    docker compose exec api python reset_password.py olokreaz@proton.me
    docker compose exec api python reset_password.py olokreaz@proton.me --admin

Локально:

    NNIR_DB=backend/data.db python reset_password.py olokreaz@proton.me
"""

from __future__ import annotations

import getpass
import hashlib
import os
import secrets
import sqlite3
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("NNIR_DB", BASE_DIR / "data.db"))


def hash_password(password: str) -> str:
    salt = secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 100_000)
    return f"{salt}${digest.hex()}"


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    flags = {a for a in argv if a.startswith("--")}

    if not args:
        print("Использование: python reset_password.py <email> [--admin]")
        return 2

    email = args[0].strip().lower()
    if not DB_PATH.exists():
        print(f"База не найдена: {DB_PATH}")
        return 1

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    users = conn.execute("SELECT id, name, email, is_admin FROM users ORDER BY created_at").fetchall()
    row = next((u for u in users if (u["email"] or "").lower() == email), None)
    if row is None:
        print(f"Пользователь {email!r} не найден. Есть такие:")
        for u in users:
            print(f"  {u['email']}  ({u['name']}, admin={bool(u['is_admin'])})")
        conn.close()
        return 1

    password = getpass.getpass(f"Новый пароль для {email}: ")
    if len(password) < 6:
        print("Слишком коротко: нужно минимум 6 символов.")
        conn.close()
        return 1
    if password != getpass.getpass("Повторите пароль: "):
        print("Пароли не совпали.")
        conn.close()
        return 1

    conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(password), row["id"]))
    # Старые сессии гасим: после смены пароля токены не должны работать.
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))
    if "--admin" in flags:
        conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (row["id"],))
    conn.commit()

    is_admin = conn.execute("SELECT is_admin FROM users WHERE id = ?", (row["id"],)).fetchone()[0]
    conn.close()
    print(f"Готово: пароль обновлён для {email}, сессии сброшены, admin={bool(is_admin)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
