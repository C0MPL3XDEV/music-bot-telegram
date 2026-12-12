from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List


def _parse_csv(value: str) -> List[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _parse_int_csv(value: str) -> set[int]:
    result: set[int] = set()
    for item in value.split(","):
        item = item.strip()
        if item:
            try:
                result.add(int(item))
            except ValueError:
                pass
    return result


def _parse_bool(value: str, default: bool = False) -> bool:
    v = value.strip().lower()
    if v in {"1", "true", "yes", "on"}:
        return True
    if v in {"0", "false", "no", "off"}:
        return False
    return default


@dataclass
class Settings:
    # Telegram
    telegram_bot_token: str
    allowed_user_ids: set[int] = field(default_factory=set)
    admin_user_ids: set[int] = field(default_factory=set)

    # Mornye
    download_dir: Path = Path("/downloads")
    mornye_registries: List[str] = field(default_factory=list)
    mornye_services: List[str] = field(default_factory=list)
    mornye_auto_install: List[str] = field(default_factory=list)
    mornye_default_quality: str = "LOSSLESS"
    max_concurrent_downloads: int = 2
    keep_files_on_server: bool = False
    telegram_max_mb: float = 49.0
    send_lyrics: bool = True
    db_path: Path = field(
        default_factory=lambda: Path.home() / ".mornye" / "bot.sqlite3"
    )

    @classmethod
    def from_env(cls) -> "Settings":
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise RuntimeError(
                "TELEGRAM_BOT_TOKEN mancante! Configuralo nel file .env."
            )

        allowed = _parse_int_csv(os.getenv("ALLOWED_USER_IDS", ""))
        admins = _parse_int_csv(os.getenv("ADMIN_USER_IDS", ""))
        if not admins and allowed:
            admins = set(allowed)

        registries = _parse_csv(
            os.getenv(
                "MORNYE_REGISTRIES",
                "https://raw.githubusercontent.com/mornyeapp/Mornye-Extension/main/registry-unified.json",
            )
        )
        services = _parse_csv(
            os.getenv(
                "MORNYE_SERVICES",
                "ext:tidal-web,ext:qobuz-web,ext:deezer",
            )
        )
        auto_install = _parse_csv(
            os.getenv(
                "MORNYE_AUTO_INSTALL_EXTENSIONS",
                "utilities,tidal-web,qobuz-web,deezer",
            )
        )

        download_dir = Path(os.getenv("DOWNLOAD_DIR", "/downloads"))
        download_dir.mkdir(parents=True, exist_ok=True)

        return cls(
            telegram_bot_token=token,
            allowed_user_ids=allowed,
            admin_user_ids=admins,
            download_dir=download_dir,
            mornye_registries=registries,
            mornye_services=services,
            mornye_auto_install=auto_install,
            mornye_default_quality=os.getenv("MORNYE_QUALITY", "LOSSLESS").strip().upper(),
            max_concurrent_downloads=max(
                1, int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))
            ),
            keep_files_on_server=_parse_bool(
                os.getenv("KEEP_FILES_ON_SERVER", "false"), default=False
            ),
            telegram_max_mb=float(os.getenv("TELEGRAM_MAX_MB", "49.0")),
            send_lyrics=_parse_bool(os.getenv("SEND_LYRICS", "true"), default=True),
            db_path=Path(
                os.getenv(
                    "BOT_DB_PATH",
                    str(Path.home() / ".mornye" / "bot.sqlite3"),
                )
            ),
        )

    def is_allowed(self, user_id: int) -> bool:
        if not self.allowed_user_ids:
            return True
        return user_id in self.allowed_user_ids or user_id in self.admin_user_ids

    def is_admin(self, user_id: int) -> bool:
        if not self.admin_user_ids:
            return True
        return user_id in self.admin_user_ids
