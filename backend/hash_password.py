"""Generate a salted scrypt password hash for AUTH_USERS_JSON in .env.

Usage:
    python -m backend.hash_password
"""
from __future__ import annotations

import getpass
import json

from backend.auth import hash_password


def main() -> None:
    username = input("Username: ").strip()
    if not username:
        raise SystemExit("Username cannot be empty.")
    name = input(f"Display name [{username}]: ").strip() or username
    role = input("Role [operator]: ").strip() or "operator"
    password = getpass.getpass("Password: ")
    if len(password) < 12:
        raise SystemExit("Use a password of at least 12 characters.")
    entry = {username: {"hash": hash_password(password), "name": name, "role": role}}
    print("\nAdd or merge this into AUTH_USERS_JSON in .env:")
    print(json.dumps(entry))


if __name__ == "__main__":
    main()

