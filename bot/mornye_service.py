from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict, List, Optional

import httpx

from .config import Settings

logger = logging.getLogger(__name__)

URL_PATTERN = re.compile(r"https?://\S+", re.IGNORECASE)
AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".ogg", ".opus", ".wav", ".alac"}

PROVIDER_LABELS: Dict[str, str] = {
    "ext:tidal-web": "Tidal",
    "ext:qobuz-web": "Qobuz",
    "ext:deezer": "Deezer",
    "ext:amazon-music": "Amazon Music",
    "ext:youtube-music": "YouTube Music",
    "ext:apple-music": "Apple Music",
    "ext:soundcloud": "SoundCloud",
}


@dataclass
class SearchItem:
    id: str
    title: str
    artist: str
    album: str
    item_type: str  # "track" | "album"
    url: str
    duration_sec: int = 0
    cover_url: str = ""
    source: str = "deezer"


@dataclass
class ExtensionInfo:
    id: str
    display_name: str
    version: str
    description: str
    category: str
    runtime: str
    registry_url: str
    download_url: str = ""
    tags: List[str] = field(default_factory=list)


@dataclass
class DownloadResult:
    ok: bool
    message: str
    files: List[Path] = field(default_factory=list)
    job_dir: Optional[Path] = None


class MornyeService:
    """Wrapper asincrono attorno a Mornye-Python e Mornye-Extension."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.services: List[str] = list(settings.mornye_services)
        self._apply_registry_env()

    def _apply_registry_env(self) -> None:
        if self.settings.mornye_registries:
            os.environ["MORNYE_REGISTRIES"] = ",".join(self.settings.mornye_registries)

    def get_available_providers(self) -> List[tuple[str, str]]:
        """
        Restituisce la lista di (service_id, label) selezionabili dall'utente:
        combina quelli configurati in MORNYE_SERVICES + le estensioni installate
        che sono davvero provider di download (spotify-web, utilities, ecc. no).
        """
        ordered: List[str] = list(self.services)
        for info in self.list_installed_extension_infos():
            if info["id"] == "utilities" or not info["download_provider"]:
                continue
            svc = f"ext:{info['id']}"
            if svc not in ordered:
                ordered.append(svc)

        providers: List[tuple[str, str]] = []
        for svc in ordered:
            label = PROVIDER_LABELS.get(svc, svc.replace("ext:", "").replace("-", " ").title())
            providers.append((svc, label))
        return providers

    # ------------------------------------------------------------------
    # Gestione Estensioni (Mornye-Extension)
    # ------------------------------------------------------------------
    async def fetch_registry_catalog(self) -> List[ExtensionInfo]:
        """Scarica il catalogo delle estensioni dai registry JSON configurati."""
        catalog: Dict[str, ExtensionInfo] = {}
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            for reg_url in self.settings.mornye_registries:
                try:
                    resp = await client.get(reg_url)
                    resp.raise_for_status()
                    payload = resp.json()
                except Exception as exc:
                    logger.warning("Impossibile leggere registry %s: %s", reg_url, exc)
                    continue

                raw_items = (
                    payload.get("extensions", [])
                    if isinstance(payload, dict)
                    else payload
                    if isinstance(payload, list)
                    else []
                )
                for item in raw_items:
                    if not isinstance(item, dict) or not item.get("id"):
                        continue
                    ext_id = str(item["id"])
                    catalog[ext_id] = ExtensionInfo(
                        id=ext_id,
                        display_name=str(item.get("display_name") or item.get("name") or ext_id),
                        version=str(item.get("version") or "?"),
                        description=str(item.get("description") or ""),
                        category=str(item.get("category") or "other"),
                        runtime=str(item.get("runtime") or "js"),
                        registry_url=reg_url,
                        download_url=str(item.get("download_url") or ""),
                        tags=list(item.get("tags") or []),
                    )
        return sorted(catalog.values(), key=lambda x: (x.category, x.display_name.lower()))

    @staticmethod
    def _installed_id(item: Any) -> Optional[str]:
        """Estrae l'ID da un InstalledExtension, da un dict o da una stringa."""
        if isinstance(item, str):
            return item or None
        if isinstance(item, dict):
            value = item.get("id") or item.get("name")
            return str(value) if value else None
        for attr in ("id", "name", "ext_id"):
            value = getattr(item, attr, None)
            if value:
                return str(value)
        return None

    def list_installed_extension_infos(self) -> List[dict]:
        """
        Elenca le estensioni installate con i metadati che servono alla UI.

        Nota: `ExtensionManager.list_installed()` restituisce oggetti
        `InstalledExtension` (con attributo `.name`), NON stringhe e non
        oggetti con `.id`. Il codice precedente cercava solo `.id`, quindi
        otteneva sempre una lista vuota: il bot mostrava ogni estensione
        come "non installata" e non aggiungeva mai i nuovi provider.
        """
        infos: List[dict] = []
        try:
            from mornye.extensions import ExtensionManager

            try:
                em = ExtensionManager(auto_install_downloads=False)
            except TypeError:
                em = ExtensionManager()

            for item in em.list_installed():
                ext_id = self._installed_id(item)
                if not ext_id:
                    continue
                manifest = getattr(item, "manifest", None) or {}
                types = getattr(item, "types", None)
                if types is None and isinstance(manifest, dict):
                    types = manifest.get("type") or []
                infos.append(
                    {
                        "id": ext_id,
                        "display_name": str(
                            getattr(item, "display_name", "") or ext_id
                        ),
                        "version": str(getattr(item, "version", "") or ""),
                        "download_provider": "download_provider" in (types or []),
                    }
                )
        except Exception as exc:
            logger.debug("Lettura estensioni via API fallita (%s), uso il filesystem.", exc)

        if infos:
            return sorted(infos, key=lambda info: info["id"])
        return self._installed_infos_from_disk()

    def _installed_infos_from_disk(self) -> List[dict]:
        """Fallback: legge i manifest dalla cartella delle estensioni."""
        ext_dir = Path.home() / ".mornye" / "extensions"
        infos: List[dict] = []
        if not ext_dir.exists():
            return infos

        for path in sorted(ext_dir.iterdir()):
            if not path.is_dir() or path.name.startswith("."):
                continue
            manifest: Dict[str, Any] = {}
            manifest_path = path / "manifest.json"
            if manifest_path.exists():
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                except Exception:
                    manifest = {}
            types = manifest.get("type") or []
            infos.append(
                {
                    "id": path.name,
                    "display_name": str(manifest.get("displayName") or path.name),
                    "version": str(manifest.get("version") or ""),
                    "download_provider": "download_provider" in types,
                }
            )
        return infos

    def list_installed_extensions(self) -> List[str]:
        """Restituisce gli ID delle estensioni installate localmente."""
        return [info["id"] for info in self.list_installed_extension_infos()]

    async def install_extension(
        self, ext_id: str, registry_url: Optional[str] = None
    ) -> tuple[bool, str]:
        """Installa o aggiorna un'estensione da Mornye-Extension."""
        target_reg = registry_url or (
            self.settings.mornye_registries[0] if self.settings.mornye_registries else None
        )

        def _sync_install() -> tuple[bool, str]:
            try:
                from mornye.extensions import ExtensionManager

                # auto_install_downloads=False: senza, il solo costruttore
                # sincronizza TUTTO il registry (decine di estensioni) prima
                # ancora di installare quella richiesta, e il tap sembra
                # non fare nulla.
                try:
                    em = ExtensionManager(auto_install_downloads=False)
                except TypeError:
                    em = ExtensionManager()
                if not hasattr(em, "install"):
                    return False, "ExtensionManager.install non disponibile in questa versione."

                sig = inspect.signature(em.install)
                kwargs: Dict[str, Any] = {}
                if target_reg and "registry_url" in sig.parameters:
                    kwargs["registry_url"] = target_reg
                elif target_reg and "registry" in sig.parameters:
                    kwargs["registry"] = target_reg

                before = em.get_installed(ext_id)
                before_version = getattr(before, "version", None) if before else None

                em.install(ext_id, **kwargs)

                # Verifica reale: prima si diceva "installata" a prescindere.
                after = em.get_installed(ext_id)
                if after is None:
                    return False, (
                        f"Installazione di {ext_id} non confermata: "
                        "l'estensione non risulta presente dopo l'installazione."
                    )
                version = getattr(after, "version", "") or "?"
                if before_version == version:
                    return True, f"Estensione {ext_id} già presente (v{version})."
                return True, f"Estensione {ext_id} installata correttamente (v{version})."
            except Exception as exc:
                return False, f"Errore installazione {ext_id}: {exc}"

        return await asyncio.to_thread(_sync_install)

    async def bootstrap_extensions(self) -> List[str]:
        """Installa automaticamente all'avvio le estensioni configurate."""
        logs: List[str] = []
        installed = set(self.list_installed_extensions())
        for ext_id in self.settings.mornye_auto_install:
            if ext_id in installed:
                logs.append(f"OK (già presente): {ext_id}")
                continue
            ok, msg = await self.install_extension(ext_id)
            logs.append(f"{'OK' if ok else 'ERR'}: {msg}")
            logger.info("Bootstrap extension %s -> %s", ext_id, msg)
        return logs

    # ------------------------------------------------------------------
    # Ricerca per titolo (Brani)
    # ------------------------------------------------------------------
    async def search(self, query: str, limit: int = 8, offset: int = 0) -> List[SearchItem]:
        """
        Cerca brani per titolo/artista:
        1. Deezer public API (connessione diretta, perché Deezer blocca IP WARP con 403)
        2. Fallback automatico su iTunes Search API (Apple Music)
        """
        try:
            items = await self._search_deezer(query, limit=limit, offset=offset)
            if items:
                return items
        except Exception as exc:
            logger.warning("Ricerca Deezer fallita (%s), uso fallback iTunes...", exc)

        return await self._search_itunes(query, limit=limit, offset=offset)

    @staticmethod
    def _deezer_item(entry: dict) -> SearchItem:
        artist_name = (entry.get("artist") or {}).get("name", "Artista sconosciuto")
        album_title = (entry.get("album") or {}).get("title", "")
        cover = (entry.get("album") or {}).get("cover_medium", "")
        return SearchItem(
            id=str(entry.get("id", "")),
            title=str(entry.get("title", "Senza titolo")),
            artist=str(artist_name),
            album=str(album_title),
            item_type="track",
            url=str(entry.get("link", "")),
            duration_sec=int(entry.get("duration") or 0),
            cover_url=str(cover),
            source="deezer",
        )

    async def _search_deezer(
        self, query: str, limit: int = 8, offset: int = 0
    ) -> List[SearchItem]:
        url = "https://api.deezer.com/search/track"
        results: List[SearchItem] = []

        # trust_env=False evita che api.deezer.com passi dal proxy WARP (che riceve 403)
        params: Dict[str, Any] = {"q": query, "limit": limit}
        if offset > 0:
            params["index"] = offset
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()

        for entry in data.get("data", []):
            results.append(self._deezer_item(entry))
        return results

    async def charts(self, limit: int = 10) -> List[SearchItem]:
        """I brani più ascoltati del momento (classifica Deezer)."""
        url = "https://api.deezer.com/chart/0/tracks"
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            resp = await client.get(url, params={"limit": limit})
            resp.raise_for_status()
            data = resp.json()
        return [self._deezer_item(entry) for entry in data.get("data", [])]

    async def _search_itunes(
        self, query: str, limit: int = 8, offset: int = 0
    ) -> List[SearchItem]:
        url = "https://itunes.apple.com/search"
        results: List[SearchItem] = []

        params: Dict[str, Any] = {"term": query, "entity": "song", "limit": limit}
        if offset > 0:
            params["offset"] = offset
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()

        for entry in data.get("results", []):
            track_url = str(entry.get("trackViewUrl") or "")
            if not track_url:
                continue
            results.append(
                SearchItem(
                    id=str(entry.get("trackId", "")),
                    title=str(entry.get("trackName", "Senza titolo")),
                    artist=str(entry.get("artistName", "Artista sconosciuto")),
                    album=str(entry.get("collectionName", "")),
                    item_type="track",
                    url=track_url,
                    duration_sec=int((entry.get("trackTimeMillis") or 0) // 1000),
                    cover_url=str(entry.get("artworkUrl100") or ""),
                    source="itunes",
                )
            )
        return results

    # ------------------------------------------------------------------
    # Download tramite AsyncMornye in cartella isolata per job
    # ------------------------------------------------------------------
    @staticmethod
    def _find_audio_files(folder: Path) -> List[Path]:
        if not folder.exists():
            return []
        return sorted(
            p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXTS
        )

    async def download_url(
        self,
        url: str,
        output_dir: Path,
        services: List[str],
        quality: str,
        progress_cb: Optional[Callable[[str], Coroutine[Any, Any, None]]] = None,
    ) -> DownloadResult:
        """Scarica una traccia/album con provider e qualità scelti dall'utente."""
        output_dir.mkdir(parents=True, exist_ok=True)

        if progress_cb:
            await progress_cb(
                f"Download con Mornye...\n"
                f"Provider: {', '.join(services)}\n"
                f"Qualità: {quality}"
            )

        # 1) Tentativo primario: AsyncMornye Python API
        api_error: Optional[str] = None
        try:
            from mornye import AsyncMornye

            init_kwargs: Dict[str, Any] = {
                "output_dir": str(output_dir),
                "services": services,
                "quality": quality,
            }
            sig = inspect.signature(AsyncMornye.__init__)
            if not any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                init_kwargs = {k: v for k, v in init_kwargs.items() if k in sig.parameters}

            async with AsyncMornye(**init_kwargs) as client:
                lower = url.lower()
                if "/track/" in lower and hasattr(client, "download_track"):
                    await client.download_track(url)
                elif hasattr(client, "download_batch"):
                    await client.download_batch([url])
                elif hasattr(client, "download"):
                    await client.download(url)
                elif hasattr(client, "download_track"):
                    await client.download_track(url)
                else:
                    raise AttributeError("Nessun metodo download trovato su AsyncMornye.")

            files = self._find_audio_files(output_dir)
            if files:
                return DownloadResult(
                    ok=True,
                    message=f"Scaricati {len(files)} file.",
                    files=files,
                    job_dir=output_dir,
                )
            api_error = "Nessun file audio trovato dopo AsyncMornye."
        except Exception as exc:
            api_error = str(exc)
            logger.warning("AsyncMornye errore, provo fallback CLI: %s", exc)

        # 2) Fallback: CLI ufficiale `mornye`
        if progress_cb:
            await progress_cb("Riprovo tramite CLI Mornye...")

        cli_ok, cli_output = await self._download_via_cli(url, output_dir, services, quality)
        files = self._find_audio_files(output_dir)

        if cli_ok and files:
            return DownloadResult(
                ok=True,
                message=f"Scaricati {len(files)} file.",
                files=files,
                job_dir=output_dir,
            )

        err_summary = cli_output.strip()[-400:] if cli_output else (api_error or "Errore sconosciuto")
        return DownloadResult(
            ok=False,
            message=f"Download fallito.\nAPI: {api_error}\nCLI: {err_summary}",
            files=files,
            job_dir=output_dir,
        )

    async def _download_via_cli(
        self, url: str, output_dir: Path, services: List[str], quality: str
    ) -> tuple[bool, str]:
        cmd = ["mornye"]
        for reg in self.settings.mornye_registries:
            cmd.extend(["--registries", reg])
        for svc in services:
            cmd.extend(["--service", svc])
        cmd.extend(["--quality", quality, url, str(output_dir)])

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=os.environ.copy(),
            )
            stdout, _ = await proc.communicate()
            output = stdout.decode("utf-8", errors="replace") if stdout else ""
            return proc.returncode == 0, output
        except FileNotFoundError:
            return False, "Eseguibile CLI `mornye` non trovato nel PATH."
        except Exception as exc:
            return False, str(exc)

    async def ensure_telegram_size(self, audio_path: Path) -> tuple[Path, Optional[str]]:
        """
        Se il file supera il limite di 50 MB di Telegram Bot API,
        crea una copia MP3 320kbps con FFmpeg preservando i metadati.
        """
        max_bytes = int(self.settings.telegram_max_mb * 1024 * 1024)
        if audio_path.stat().st_size <= max_bytes:
            return audio_path, None

        mp3_path = audio_path.with_suffix(".telegram.mp3")
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-i",
            str(audio_path),
            "-map",
            "0:a:0",
            "-map_metadata",
            "0",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "320k",
            str(mp3_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode == 0 and mp3_path.exists():
            return (
                mp3_path,
                "File originale > 50 MB (limite Telegram): convertito automaticamente in MP3 320kbps.",
            )
        err = stderr.decode("utf-8", errors="replace")[-200:] if stderr else "errore ffmpeg"
        raise RuntimeError(f"File > 50 MB e conversione FFmpeg fallita: {err}")

    @staticmethod
    def extract_urls(text: str) -> List[str]:
        return URL_PATTERN.findall(text or "")
