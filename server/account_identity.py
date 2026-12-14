"""账号类型与磁盘上的持久化浏览器资料。"""
from __future__ import annotations

import hashlib
from pathlib import Path

ACCOUNT_TYPES = ("claude", "chatgpt", "google")
PROFILE_DISCARD_MARKER = ".discard-profile"


def profile_path(root: Path, email: str, account_type: str) -> Path:
    if account_type not in ACCOUNT_TYPES:
        raise ValueError("不支持的账号类型")
    key = hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()
    return (root if account_type == "claude" else root / account_type) / key


def available_profiles(root: Path, email: str) -> list[str]:
    return [kind for kind in ACCOUNT_TYPES
            if (path := profile_path(root, email, kind)).is_dir()
            and not (path / PROFILE_DISCARD_MARKER).exists()]
