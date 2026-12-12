from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

LRCLIB_GET = "https://lrclib.net/api/get"
LRCLIB_SEARCH = "https://lrclib.net/api/search"
_HEADERS = {"User-Agent": "mornye-telegram-bot/1.0 (personal use)"}


def _pick(data: dict) -> Tuple[Optional[str], Optional[str]]:
    synced = (data.get("syncedLyrics") or "").strip() or None
    plain = (data.get("plainLyrics") or "").strip() or None
    return synced, plain


async def fetch_lyrics(
    artist: str,
    title: str,
    album: str = "",
    duration_sec: int = 0,
) -> Tuple[Optional[str], Optional[str]]:
    """Cerca il testo su LRCLIB.

    Ritorna (lrc_sincronizzato, testo_semplice); entrambi None se non trovato.
    """
    artist = (artist or "").strip()
    title = (title or "").strip()
    if not artist or not title:
        return None, None

    params: Dict[str, Any] = {"artist_name": artist, "track_name": title}
    if album:
        params["album_name"] = album
    if duration_sec:
        params["duration"] = int(duration_sec)

    try:
        async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
            resp = await client.get(LRCLIB_GET, params=params, headers=_HEADERS)
            if resp.status_code == 200:
                return _pick(resp.json())

            # Fallback: ricerca libera per titolo + artista
            resp = await client.get(
                LRCLIB_SEARCH,
                params={"q": f"{artist} {title}".strip()},
                headers=_HEADERS,
            )
            if resp.status_code != 200:
                return None, None
            results = resp.json()
            if not isinstance(results, list) or not results:
                return None, None
            # Preferisce un risultato con durata compatibile, altrimenti il primo
            best = results[0]
            if duration_sec:
                for row in results:
                    if abs(int(row.get("duration") or 0) - duration_sec) <= 3:
                        best = row
                        break
            return _pick(best)
    except Exception as exc:
        logger.debug("LRCLIB non raggiungibile: %s", exc)
        return None, None
