from __future__ import annotations

import asyncio
import html
import logging
import shutil
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Dict, List, Optional

import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
)
from dotenv import load_dotenv

from .config import Settings
from .lyrics import fetch_lyrics
from .mornye_service import MornyeService, SearchItem
from .queue_manager import DownloadQueueManager
from .storage import BotStorage

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("music-bot")

QUALITY_OPTIONS = [
    ("HI_RES", "✨ HI-RES (24-bit FLAC)"),
    ("LOSSLESS", "💿 LOSSLESS (16-bit FLAC)"),
    ("HIGH", "🎧 HIGH (320 kbps)"),
    ("STANDARD", "📱 STANDARD (128 kbps)"),
]

PAGE_SIZE = 8
# Deezer ignora/duplica i risultati con `index` (index=8 restituisce la coda
# della pagina 0): scarichiamo una volta sola e paginiamo in locale.
SEARCH_FETCH = 50


class LRUCache(OrderedDict):
    """Cache LRU in memoria per i brani selezionati (callback_data < 64 byte)."""

    def __init__(self, maxsize: int = 300) -> None:
        super().__init__()
        self.maxsize = maxsize

    def put(self, key: str, value: SearchItem) -> None:
        self[key] = value
        self.move_to_end(key)
        while len(self) > self.maxsize:
            self.popitem(last=False)


def _fmt_duration(seconds: int) -> str:
    if seconds <= 0:
        return ""
    mins, secs = divmod(seconds, 60)
    return f"{mins}:{secs:02d}"


def _esc(text: str) -> str:
    return html.escape(text or "")


def _disk_usage_text(path: Path) -> str:
    try:
        total, used, free = shutil.disk_usage(path)
        gb = 1024**3
        return f"{used / gb:.1f} GB usati / {total / gb:.1f} GB totali ({free / gb:.1f} GB liberi)"
    except Exception:
        return "N/D"


async def _fetch_cover_bytes(cover_url: str) -> Optional[BufferedInputFile]:
    if not cover_url:
        return None
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            resp = await client.get(cover_url)
            resp.raise_for_status()
            return BufferedInputFile(resp.content, filename="cover.jpg")
    except Exception:
        return None


def _read_tags(path: Path) -> tuple[str, str, str, int]:
    """Legge i tag ID3/Vorbis (tramite mutagen) da un file audio."""
    try:
        from mutagen import File as MutagenFile

        audio = MutagenFile(str(path), easy=True)
        if audio is None:
            return "", "", "", 0
        title = str((audio.get("title") or [""])[0] or "")
        artist = str((audio.get("artist") or [""])[0] or "")
        album = str((audio.get("album") or [""])[0] or "")
        length = int(getattr(audio.info, "length", 0) or 0)
        return title, artist, album, length
    except Exception:
        return "", "", "", 0


def build_router(
    settings: Settings,
    mornye: MornyeService,
    queue: DownloadQueueManager,
    storage: BotStorage,
) -> Router:
    router = Router()
    track_cache = LRUCache(maxsize=300)
    page_cache: "OrderedDict[str, tuple[str, int]]" = OrderedDict()
    search_cache: "OrderedDict[str, List[SearchItem]]" = OrderedDict()
    started_at = time.monotonic()

    def _page_token(query: str, offset: int) -> str:
        token = uuid.uuid4().hex[:10]
        page_cache[token] = (query, offset)
        while len(page_cache) > 200:
            page_cache.popitem(last=False)
        return token

    def _safe_filename(name: str, fallback: str = "lyrics") -> str:
        cleaned = "".join(
            ch for ch in (name or "") if ch.isalnum() or ch in " -_().'"
        ).strip()
        return (cleaned or fallback)[:80]

    def _authorized(user_id: Optional[int]) -> bool:
        allowed = user_id is not None and settings.is_allowed(user_id)
        if user_id is not None and not allowed:
            logger.info("Accesso negato: user_id=%s", user_id)
        return allowed

    def _is_admin(user_id: Optional[int]) -> bool:
        return user_id is not None and settings.is_admin(user_id)

    def _provider_keyboard(token: str) -> InlineKeyboardMarkup:
        providers = mornye.get_available_providers()
        buttons: List[List[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    text="⚡ Auto (prova i provider in ordine)",
                    callback_data=f"prv:{token}:auto",
                )
            ]
        ]
        row: List[InlineKeyboardButton] = []
        for idx, (_svc, label) in enumerate(providers):
            row.append(
                InlineKeyboardButton(
                    text=f"🎵 {label}",
                    callback_data=f"prv:{token}:{idx}",
                )
            )
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        return InlineKeyboardMarkup(inline_keyboard=buttons)

    def _quality_keyboard(token: str, provider_key: str) -> InlineKeyboardMarkup:
        buttons = [
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"go:{token}:{provider_key}:{code}",
                )
            ]
            for code, label in QUALITY_OPTIONS
        ]
        buttons.append(
            [
                InlineKeyboardButton(
                    text="⬅️ Cambia provider",
                    callback_data=f"sel:{token}",
                )
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=buttons)

    def _resolve_provider(provider_key: str) -> tuple[List[str], str]:
        providers = mornye.get_available_providers()
        if provider_key == "auto" or not providers:
            svcs = [svc for svc, _ in providers] or list(mornye.services)
            return svcs, "Auto (Fallback)"
        try:
            idx = int(provider_key)
            svc, label = providers[idx]
            return [svc], label
        except (ValueError, IndexError):
            svcs = [svc for svc, _ in providers] or list(mornye.services)
            return svcs, "Auto (Fallback)"

    async def _show_provider_step(target: Message, token: str, edit: bool = True) -> None:
        item: Optional[SearchItem] = track_cache.get(token)
        if not item:
            text = "⚠️ Selezione scaduta, ripeti la ricerca."
            if edit:
                await target.edit_text(text)
            else:
                await target.answer(text)
            return

        dur = _fmt_duration(item.duration_sec)
        dur_line = f"\n⏱️ Durata: {dur}" if dur else ""
        album_line = f"\n💿 Album: {_esc(item.album)}" if item.album else ""

        text = (
            f"🎵 <b>{_esc(item.title)}</b>\n"
            f"👤 {_esc(item.artist)}{album_line}{dur_line}\n\n"
            "<b>Passo 1/2 — Scegli il provider Mornye:</b>"
        )
        kb = _provider_keyboard(token)
        if edit:
            await target.edit_text(text, reply_markup=kb)
        else:
            await target.answer(text, reply_markup=kb)

    async def _send_lyrics(message: Message, item: SearchItem) -> None:
        if item.title.startswith("http") or item.artist in ("", "Link diretto"):
            return
        try:
            synced, plain = await fetch_lyrics(
                item.artist, item.title, item.album, item.duration_sec
            )
        except Exception as exc:
            logger.debug("Lyrics non disponibili: %s", exc)
            return
        text = synced or plain
        if not text:
            return
        ext = "lrc" if synced else "txt"
        filename = (
            f"{_safe_filename(item.artist)} - {_safe_filename(item.title)}.{ext}"
        )
        caption = "📝 Testo sincronizzato (.lrc)" if synced else "📝 Testo del brano"
        await message.answer_document(
            document=BufferedInputFile(text.encode("utf-8"), filename=filename),
            caption=caption,
        )

    async def _run_download_and_send(
        message: Message,
        item: SearchItem,
        services: List[str],
        provider_label: str,
        quality: str,
        user_id: int,
    ) -> None:
        label = f"{item.title} — {item.artist}" if item.artist else item.title
        status_msg = await message.answer(
            f"⏳ Avvio download: <b>{_esc(label)}</b>\n"
            f"Provider: <code>{_esc(provider_label)}</code> | Qualità: <code>{_esc(quality)}</code>"
        )
        last_text = ""

        async def _update(text: str) -> None:
            nonlocal last_text
            if text == last_text:
                return
            last_text = text
            try:
                await status_msg.edit_text(_esc(text))
            except Exception:
                pass

        result = await queue.enqueue_and_run(
            url=item.url,
            label=label,
            user_id=user_id,
            services=services,
            quality=quality,
            on_update=_update,
        )

        if not result.ok or not result.files:
            await status_msg.edit_text(
                f"❌ <b>{_esc(label)}</b>\n{_esc(result.message)}"
            )
            if result.job_dir and result.job_dir.exists() and not settings.keep_files_on_server:
                shutil.rmtree(result.job_dir, ignore_errors=True)
            return

        try:
            total = len(result.files)
            await status_msg.edit_text(
                f"📤 Invio {total} file audio su Telegram...\n"
                f"<b>{_esc(label)}</b>"
            )
            thumb = await _fetch_cover_bytes(item.cover_url)

            # Link incollato (titolo = URL): recupera i metadati dal file scaricato
            send_title, send_artist, send_album, send_duration = (
                item.title,
                item.artist,
                item.album,
                item.duration_sec,
            )
            if (not send_title or send_title.startswith("http")) and total == 1:
                tag_title, tag_artist, tag_album, tag_duration = _read_tags(
                    result.files[0]
                )
                send_title = tag_title or Path(item.url).name or result.files[0].stem
                send_artist = tag_artist or send_artist
                send_album = tag_album or send_album
                send_duration = tag_duration or send_duration

            fav_token = uuid.uuid4().hex[:8]
            track_cache.put(fav_token, item)
            fav_kb = (
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="⭐ Salva nei preferiti",
                                callback_data=f"fav:{fav_token}",
                            )
                        ]
                    ]
                )
                if total == 1
                else None
            )

            for index, audio_path in enumerate(result.files, start=1):
                if message.bot:
                    await message.bot.send_chat_action(
                        chat_id=message.chat.id, action=ChatAction.UPLOAD_VOICE
                    )

                send_path, note = await mornye.ensure_telegram_size(audio_path)
                size_mb = send_path.stat().st_size / (1024 * 1024)
                ext_label = send_path.suffix.lstrip(".").upper()

                if total == 1:
                    caption = (
                        f"🎵 <b>{_esc(send_title)}</b> — {_esc(send_artist)}\n"
                        f"Provider: <code>{_esc(provider_label)}</code> | "
                        f"Qualità: <code>{_esc(quality)}</code> ({ext_label}, {size_mb:.1f} MB)"
                    )
                    if note:
                        caption += f"\nℹ️ {_esc(note)}"
                    audio_kwargs: Dict[str, object] = {
                        "title": send_title or audio_path.stem,
                        "performer": send_artist or None,
                        "duration": send_duration or None,
                    }
                    markup = fav_kb
                else:
                    # Album/playlist: caption per file, metadati ID3 del file
                    caption = (
                        f"🎵 <b>{_esc(audio_path.stem)}</b>\n"
                        f"📀 {index}/{total} · {_esc(provider_label)} · "
                        f"{_esc(quality)} ({ext_label}, {size_mb:.1f} MB)"
                    )
                    if note:
                        caption += f"\nℹ️ {_esc(note)}"
                    audio_kwargs = {}
                    markup = None

                await message.answer_audio(
                    audio=FSInputFile(send_path),
                    caption=caption,
                    thumbnail=thumb,
                    reply_markup=markup,
                    **audio_kwargs,
                )

            storage.add_history(
                user_id=user_id,
                title=send_title,
                artist=send_artist,
                album=send_album,
                url=item.url,
                provider=provider_label,
                quality=quality,
            )

            if total == 1 and settings.send_lyrics:
                await _send_lyrics(
                    message,
                    SearchItem(
                        id=item.id,
                        title=send_title,
                        artist=send_artist,
                        album=send_album,
                        item_type=item.item_type,
                        url=item.url,
                        duration_sec=send_duration,
                        cover_url=item.cover_url,
                        source=item.source,
                    ),
                )

            await status_msg.delete()
        except Exception as exc:
            logger.exception("Errore invio audio su Telegram")
            await status_msg.edit_text(
                f"❌ Errore durante l'invio su Telegram: <code>{_esc(str(exc))}</code>"
            )
        finally:
            if result.job_dir and result.job_dir.exists() and not settings.keep_files_on_server:
                shutil.rmtree(result.job_dir, ignore_errors=True)

    def _track_list(
        items: List[SearchItem],
    ) -> tuple[List[str], List[List[InlineKeyboardButton]]]:
        lines: List[str] = []
        buttons: List[List[InlineKeyboardButton]] = []
        for idx, item in enumerate(items, start=1):
            token = uuid.uuid4().hex[:8]
            track_cache.put(token, item)
            dur = _fmt_duration(item.duration_sec)
            dur_str = f" [{dur}]" if dur else ""
            lines.append(
                f"{idx}. <b>{_esc(item.title)}</b> — {_esc(item.artist)}{dur_str}"
            )
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"{idx}. {item.title[:28]} — {item.artist[:18]}",
                        callback_data=f"sel:{token}",
                    )
                ]
            )
        return lines, buttons

    async def _render_search(
        target: Message, query: str, offset: int = 0, edit: bool = False
    ) -> None:
        if edit:
            wait_msg = target
        else:
            wait_msg = await target.answer(f"🔎 Cerco: <b>{_esc(query)}</b>...")

        items_all = search_cache.get(query)
        if items_all is None:
            try:
                fetched = await mornye.search(query, limit=SEARCH_FETCH)
            except Exception as exc:
                await wait_msg.edit_text(
                    f"❌ Errore ricerca: <code>{_esc(str(exc))}</code>"
                )
                return
            # Deezer a volte ripete lo stesso brano: dedupe per id.
            unique: List[SearchItem] = []
            seen: set[str] = set()
            for entry in fetched:
                key = entry.id or entry.url
                if key in seen:
                    continue
                seen.add(key)
                unique.append(entry)
            items_all = unique
            search_cache[query] = items_all
            while len(search_cache) > 50:
                search_cache.popitem(last=False)

        if not items_all:
            await wait_msg.edit_text(f"Nessun brano trovato per <b>{_esc(query)}</b>.")
            return

        if offset >= len(items_all):
            offset = max(0, (len(items_all) - 1) // PAGE_SIZE * PAGE_SIZE)

        items = items_all[offset : offset + PAGE_SIZE]
        page = offset // PAGE_SIZE + 1
        pages = (len(items_all) + PAGE_SIZE - 1) // PAGE_SIZE
        lines, buttons = _track_list(items)
        header = (
            f"🎵 Risultati per <b>{_esc(query)}</b> — pagina {page}/{pages}\n"
            "Seleziona la canzone:\n"
        )

        nav: List[InlineKeyboardButton] = []
        if offset > 0:
            nav.append(
                InlineKeyboardButton(
                    text="⬅️",
                    callback_data=f"pg:{_page_token(query, max(0, offset - PAGE_SIZE))}",
                )
            )
        if offset + PAGE_SIZE < len(items_all):
            nav.append(
                InlineKeyboardButton(
                    text="➡️",
                    callback_data=f"pg:{_page_token(query, offset + PAGE_SIZE)}",
                )
            )
        if nav:
            buttons.append(nav)

        await wait_msg.edit_text(
            header + "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )

    # ------------------------------------------------------------------
    # Comandi base
    # ------------------------------------------------------------------
    @router.message(Command("whoami", "id"))
    async def cmd_whoami(message: Message) -> None:
        user = message.from_user
        if not user:
            return
        status = "✅ autorizzato" if settings.is_allowed(user.id) else "⛔ non autorizzato"
        username = f" (@{_esc(user.username)})" if user.username else ""
        await message.answer(
            f"🆔 Il tuo ID Telegram: <code>{user.id}</code>{username}\n"
            f"Stato: {status}\n\n"
            "Se non sei autorizzato, manda questo ID all'admin."
        )

    @router.message(Command("start", "help"))
    async def cmd_start(message: Message) -> None:
        user = message.from_user
        if user is None or not settings.is_allowed(user.id):
            uid = user.id if user else "?"
            await message.answer(
                "⛔ Non sei autorizzato a usare questo bot.\n"
                f"Il tuo ID Telegram è: <code>{uid}</code>\n"
                "Mandalo all'admin per farti aggiungere."
            )
            return

        text = (
            "🎧 <b>Mornye Music Bot</b>\n\n"
            "Cerca un brano per titolo, scegli <b>provider</b> e <b>qualità</b> "
            "e ricevi subito il file audio qui in chat!\n\n"
            "<b>Come usarlo:</b>\n"
            "1. Scrivi direttamente il <b>titolo</b> (o usa <code>/search titolo</code>), "
            "oppure incolla un link (Spotify, Tidal, Qobuz, Deezer, ecc.)\n"
            "2. Tocca la canzone che vuoi (⬅️ ➡️ per cambiare pagina)\n"
            "3. Scegli il <b>provider</b> (Tidal, Qobuz, Deezer, Auto)\n"
            "4. Scegli la <b>qualità</b> (HI-RES, LOSSLESS, HIGH, STANDARD)\n\n"
            "<b>Comandi:</b>\n"
            "<code>/search &lt;titolo&gt;</code> — Cerca un brano\n"
            "<code>/discover</code> — Top brani del momento\n"
            "<code>/history</code> — Ultimi download (🔁 per riscaricarli)\n"
            "<code>/favorites</code> — I tuoi preferiti\n"
            "<code>/stats</code> — Statistiche del bot\n"
            "<code>/extensions</code> — Gestisci estensioni Mornye\n"
            "<code>/ext_install &lt;id&gt;</code> — Installa un'estensione\n"
            "<code>/status</code> — Stato bot, estensioni e coda\n\n"
            "💡 Funziona anche <b>inline</b>: scrivi <code>@nomebot titolo</code> "
            "in qualsiasi chat e scegli il brano."
        )
        await message.answer(text)

    @router.message(Command("search"))
    async def cmd_search(message: Message, command: CommandObject) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        query = (command.args or "").strip()
        if not query:
            await message.answer("Usa: <code>/search nome brano o artista</code>")
            return
        await _render_search(message, query)

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return

        installed = mornye.list_installed_extensions()
        providers = [label for _, label in mornye.get_available_providers()]
        active_jobs = queue.list_active()

        ext_line = ", ".join(installed) if installed else "Nessuna (usa /extensions)"
        jobs_line = (
            "\n".join(
                f"• <code>#{j.job_id}</code> [{j.status}] {_esc(j.label)} ({j.quality})"
                for j in active_jobs
            )
            if active_jobs
            else "Nessun download in corso"
        )

        text = (
            "📊 <b>Stato Mornye Bot</b>\n\n"
            f"<b>Provider disponibili:</b> <code>{_esc(', '.join(providers))}</code>\n"
            f"<b>Estensioni installate:</b> <code>{_esc(ext_line)}</code>\n"
            f"<b>Spazio disco:</b> {_esc(_disk_usage_text(settings.download_dir))}\n"
            f"<b>Download completati / errori:</b> {queue.completed_count} / {queue.failed_count}\n\n"
            f"<b>Coda attiva:</b>\n{jobs_line}"
        )
        await message.answer(text)

    # ------------------------------------------------------------------
    # Gestione Estensioni Mornye-Extension
    # ------------------------------------------------------------------
    async def _extensions_view(
        user_id: Optional[int],
    ) -> tuple[str, Optional[InlineKeyboardMarkup]]:
        """Testo + tastiera del catalogo, con le estensioni installate marcate."""
        catalog = await mornye.fetch_registry_catalog()
        installed_ids = set(mornye.list_installed_extensions())

        if not catalog:
            return (
                "⚠️ Impossibile leggere il catalogo `MORNYE_REGISTRIES`.\n"
                "Usa <code>/ext_install &lt;id&gt;</code>.",
                None,
            )

        lines = [
            f"🧩 <b>Estensioni Mornye</b> (installate: {len(installed_ids)})\n"
            "Tocca un'estensione per installarla/aggiornarla:"
        ]
        buttons: List[List[InlineKeyboardButton]] = []
        is_admin = _is_admin(user_id)

        for ext in catalog[:24]:
            mark = "✅" if ext.id in installed_ids else "⬇️"
            lines.append(
                f"{mark} <b>{_esc(ext.display_name)}</b> (<code>{_esc(ext.id)}</code> v{_esc(ext.version)}) [{_esc(ext.category)}]"
            )
            if is_admin:
                buttons.append(
                    [
                        InlineKeyboardButton(
                            text=f"{mark} {ext.display_name} ({ext.id})",
                            callback_data=f"ext:{ext.id}",
                        )
                    ]
                )

        kb = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
        return "\n".join(lines), kb

    @router.message(Command("extensions"))
    async def cmd_extensions(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _authorized(user_id):
            return

        wait_msg = await message.answer("🧩 Carico il catalogo da <b>Mornye-Extension</b>...")
        text, kb = await _extensions_view(user_id)
        await wait_msg.edit_text(text, reply_markup=kb)

    @router.message(Command("ext_install"))
    async def cmd_ext_install(message: Message, command: CommandObject) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _is_admin(user_id):
            await message.answer("⛔ Solo gli admin possono installare estensioni.")
            return
        ext_id = (command.args or "").strip()
        if not ext_id:
            await message.answer("Usa: <code>/ext_install tidal-web</code>")
            return
        wait_msg = await message.answer(f"⏳ Installazione estensione <code>{_esc(ext_id)}</code>...")
        ok, msg = await mornye.install_extension(ext_id)
        prefix = "✅" if ok else "❌"
        await wait_msg.edit_text(f"{prefix} {_esc(msg)}")

    # ------------------------------------------------------------------
    # Callback flusso interattivo: Canzone -> Provider -> Qualità -> Download
    # ------------------------------------------------------------------
    @router.callback_query(F.data.startswith("sel:"))
    async def cb_select_track(callback: CallbackQuery) -> None:
        if not _authorized(callback.from_user.id):
            await callback.answer("Non autorizzato", show_alert=True)
            return
        token = callback.data.split(":", 1)[1]
        await callback.answer()
        if callback.message:
            await _show_provider_step(callback.message, token, edit=True)

    @router.callback_query(F.data.startswith("prv:"))
    async def cb_select_provider(callback: CallbackQuery) -> None:
        if not _authorized(callback.from_user.id):
            await callback.answer("Non autorizzato", show_alert=True)
            return
        _, token, provider_key = callback.data.split(":", 2)
        item: Optional[SearchItem] = track_cache.get(token)
        if not item:
            await callback.answer("Selezione scaduta, ripeti la ricerca.", show_alert=True)
            return

        _svcs, provider_label = _resolve_provider(provider_key)
        await callback.answer()
        if callback.message:
            await callback.message.edit_text(
                f"🎵 <b>{_esc(item.title)}</b>\n"
                f"👤 {_esc(item.artist)}\n"
                f"📡 Provider scelto: <b>{_esc(provider_label)}</b>\n\n"
                "<b>Passo 2/2 — Scegli la qualità audio:</b>",
                reply_markup=_quality_keyboard(token, provider_key),
            )

    @router.callback_query(F.data.startswith("go:"))
    async def cb_start_download(callback: CallbackQuery) -> None:
        if not _authorized(callback.from_user.id):
            await callback.answer("Non autorizzato", show_alert=True)
            return
        _, token, provider_key, quality = callback.data.split(":", 3)
        item: Optional[SearchItem] = track_cache.get(token)
        if not item:
            await callback.answer("Selezione scaduta, ripeti la ricerca.", show_alert=True)
            return

        services, provider_label = _resolve_provider(provider_key)
        await callback.answer("Download avviato!")
        if callback.message:
            try:
                await callback.message.edit_text(
                    f"🎵 <b>{_esc(item.title)}</b> — {_esc(item.artist)}\n"
                    f"📡 Provider: <b>{_esc(provider_label)}</b> | 🎚️ Qualità: <b>{_esc(quality)}</b>\n"
                    "⬇️ Aggiunto alla coda..."
                )
            except Exception:
                pass
            asyncio.create_task(
                _run_download_and_send(
                    message=callback.message,
                    item=item,
                    services=services,
                    provider_label=provider_label,
                    quality=quality,
                    user_id=callback.from_user.id,
                )
            )

    @router.callback_query(F.data.startswith("ext:"))
    async def cb_ext_install(callback: CallbackQuery) -> None:
        if not _is_admin(callback.from_user.id):
            await callback.answer("Solo gli admin possono installare estensioni.", show_alert=True)
            return
        ext_id = callback.data.split(":", 1)[1]
        await callback.answer(f"Installo {ext_id}...")
        ok, msg = await mornye.install_extension(ext_id)
        prefix = "✅" if ok else "❌"
        if callback.message:
            # Ricostruisce il catalogo: cosi' la spunta passa subito da ⬇️ a ✅
            # (prima il messaggio restava identico e sembrava non installata).
            try:
                text, kb = await _extensions_view(callback.from_user.id)
                await callback.message.edit_text(
                    f"{prefix} {_esc(msg)}\n\n{text}", reply_markup=kb
                )
            except Exception:
                await callback.message.answer(f"{prefix} {_esc(msg)}")

    # ------------------------------------------------------------------
    # Messaggi di testo: URL -> scegli Provider/Qualità | Testo -> Ricerca titolo
    # ------------------------------------------------------------------
    @router.message(F.text & ~F.text.startswith("/"))
    async def handle_text(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _authorized(user_id):
            return

        text = (message.text or "").strip()
        urls = mornye.extract_urls(text)
        if urls:
            url = urls[0]
            token = uuid.uuid4().hex[:8]
            track_cache.put(
                token,
                SearchItem(
                    id=token,
                    title=url,
                    artist="Link diretto",
                    album="",
                    item_type="track",
                    url=url,
                ),
            )
            await _show_provider_step(message, token, edit=False)
            return

        if len(text) >= 2:
            await _render_search(message, text)

    # ------------------------------------------------------------------
    # Paginazione, classifica, cronologia, preferiti, statistiche, inline
    # ------------------------------------------------------------------
    @router.callback_query(F.data.startswith("pg:"))
    async def cb_page(callback: CallbackQuery) -> None:
        if not _authorized(callback.from_user.id):
            await callback.answer("Non autorizzato", show_alert=True)
            return
        page = page_cache.get(callback.data.split(":", 1)[1])
        if not page:
            await callback.answer("Pagina scaduta, ripeti la ricerca.", show_alert=True)
            return
        await callback.answer()
        if callback.message:
            await _render_search(callback.message, page[0], offset=page[1], edit=True)

    @router.message(Command("discover"))
    async def cmd_discover(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        wait_msg = await message.answer("🔥 Carico la classifica del momento...")
        try:
            items = await mornye.charts(limit=10)
        except Exception as exc:
            await wait_msg.edit_text(
                f"❌ Errore classifica: <code>{_esc(str(exc))}</code>"
            )
            return
        if not items:
            await wait_msg.edit_text("Nessun brano disponibile al momento.")
            return
        lines, buttons = _track_list(items)
        await wait_msg.edit_text(
            "🔥 <b>Top brani del momento</b> (Deezer)\nSeleziona una canzone:\n"
            + "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )

    @router.message(Command("history"))
    async def cmd_history(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if user_id is None or not _authorized(user_id):
            return
        rows = storage.history(user_id, 10)
        if not rows:
            await message.answer(
                "🕘 Nessun download in cronologia. Scarica qualcosa e riprova!"
            )
            return

        lines = ["🕘 <b>Ultimi download</b>\n"]
        buttons: List[List[InlineKeyboardButton]] = []
        for idx, row in enumerate(rows, start=1):
            when = time.strftime("%d/%m %H:%M", time.localtime(row["created_at"]))
            lines.append(
                f"{idx}. <b>{_esc(row['title'])}</b> — {_esc(row['artist'])} "
                f"· <i>{when}</i>"
            )
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"🔁 {row['title'][:32]}",
                        callback_data=f"histdl:{row['id']}",
                    )
                ]
            )
        await message.answer(
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )

    @router.callback_query(F.data.startswith("histdl:"))
    async def cb_history_download(callback: CallbackQuery) -> None:
        if not _authorized(callback.from_user.id):
            await callback.answer("Non autorizzato", show_alert=True)
            return
        try:
            row_id = int(callback.data.split(":", 1)[1])
        except ValueError:
            await callback.answer("Voce non valida", show_alert=True)
            return
        row = storage.history_item(callback.from_user.id, row_id)
        if not row:
            await callback.answer("Voce non trovata", show_alert=True)
            return
        item = SearchItem(
            id=f"hist{row['id']}",
            title=row["title"],
            artist=row["artist"],
            album=row["album"],
            item_type="track",
            url=row["url"],
        )
        token = uuid.uuid4().hex[:8]
        track_cache.put(token, item)
        await callback.answer()
        if callback.message:
            await _show_provider_step(callback.message, token, edit=False)

    @router.message(Command("favorites", "preferiti"))
    async def cmd_favorites(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if user_id is None or not _authorized(user_id):
            return
        rows = storage.favorites(user_id, 20)
        if not rows:
            await message.answer(
                "⭐ Nessun preferito. Dopo un download tocca <b>⭐ Salva nei preferiti</b>."
            )
            return

        lines = ["⭐ <b>I tuoi preferiti</b>\n"]
        buttons: List[List[InlineKeyboardButton]] = []
        for idx, row in enumerate(rows, start=1):
            lines.append(
                f"{idx}. <b>{_esc(row['title'])}</b> — {_esc(row['artist'])}"
            )
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"🔁 {row['title'][:30]}",
                        callback_data=f"favdl:{row['id']}",
                    ),
                    InlineKeyboardButton(
                        text="🗑",
                        callback_data=f"favrm:{row['id']}",
                    ),
                ]
            )
        await message.answer(
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )

    @router.callback_query(F.data.startswith("favdl:"))
    async def cb_favorite_download(callback: CallbackQuery) -> None:
        if not _authorized(callback.from_user.id):
            await callback.answer("Non autorizzato", show_alert=True)
            return
        try:
            row_id = int(callback.data.split(":", 1)[1])
        except ValueError:
            await callback.answer("Voce non valida", show_alert=True)
            return
        row = storage.favorite_item(callback.from_user.id, row_id)
        if not row:
            await callback.answer("Preferito non trovato", show_alert=True)
            return
        item = SearchItem(
            id=f"fav{row['id']}",
            title=row["title"],
            artist=row["artist"],
            album=row["album"],
            item_type="track",
            url=row["url"],
        )
        token = uuid.uuid4().hex[:8]
        track_cache.put(token, item)
        await callback.answer()
        if callback.message:
            await _show_provider_step(callback.message, token, edit=False)

    @router.callback_query(F.data.startswith("favrm:"))
    async def cb_favorite_remove(callback: CallbackQuery) -> None:
        if not _authorized(callback.from_user.id):
            await callback.answer("Non autorizzato", show_alert=True)
            return
        try:
            row_id = int(callback.data.split(":", 1)[1])
        except ValueError:
            await callback.answer("Voce non valida", show_alert=True)
            return
        removed = storage.remove_favorite(callback.from_user.id, row_id)
        await callback.answer(
            "🗑 Rimosso dai preferiti" if removed else "Già rimosso", show_alert=False
        )

    @router.callback_query(F.data.startswith("fav:"))
    async def cb_favorite_add(callback: CallbackQuery) -> None:
        if not _authorized(callback.from_user.id):
            await callback.answer("Non autorizzato", show_alert=True)
            return
        item = track_cache.get(callback.data.split(":", 1)[1])
        if not item:
            await callback.answer("Selezione scaduta", show_alert=True)
            return
        added = storage.add_favorite(
            callback.from_user.id, item.title, item.artist, item.album, item.url
        )
        await callback.answer(
            "⭐ Aggiunto ai preferiti" if added else "Già nei preferiti",
            show_alert=False,
        )

    @router.message(Command("stats"))
    async def cmd_stats(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        stats = storage.stats()
        uptime = int(time.monotonic() - started_at)
        hours, rem = divmod(uptime, 3600)
        minutes, seconds = divmod(rem, 60)
        top = "\n".join(
            f"  {idx}. {_esc(artist)} — {count}"
            for idx, (artist, count) in enumerate(stats["top_artists"], start=1)
        ) or "  —"
        text = (
            "📈 <b>Statistiche</b>\n\n"
            f"<b>Download totali:</b> {stats['total']}\n"
            f"<b>Ultime 24h:</b> {stats['today']} · <b>7 giorni:</b> {stats['week']}\n"
            f"<b>Utenti:</b> {stats['users']} · <b>Preferiti:</b> {stats['favorites']}\n"
            f"<b>Sessione:</b> {queue.completed_count} completati / "
            f"{queue.failed_count} errori\n"
            f"<b>Uptime:</b> {hours}h {minutes}m {seconds}s\n\n"
            "<b>Artisti più scaricati:</b>\n" + top
        )
        await message.answer(text)

    @router.inline_query()
    async def inline_search(inline_query: InlineQuery) -> None:
        if not _authorized(inline_query.from_user.id):
            await inline_query.answer([], cache_time=0, is_personal=True)
            return
        query = (inline_query.query or "").strip()
        if len(query) < 2:
            await inline_query.answer([], cache_time=0, is_personal=True)
            return
        try:
            items = await mornye.search(query, limit=10)
        except Exception:
            await inline_query.answer([], cache_time=0, is_personal=True)
            return

        results: List[InlineQueryResultArticle] = []
        for item in items:
            results.append(
                InlineQueryResultArticle(
                    id=item.id or uuid.uuid4().hex[:10],
                    title=f"{item.title} — {item.artist}",
                    description=(item.album or "Deezer")[:120],
                    thumbnail_url=item.cover_url or None,
                    input_message_content=InputTextMessageContent(
                        message_text=item.url
                    ),
                )
            )
        await inline_query.answer(results, cache_time=30, is_personal=True)

    return router


async def main() -> None:
    load_dotenv()
    settings = Settings.from_env()
    mornye = MornyeService(settings)
    queue = DownloadQueueManager(
        mornye=mornye,
        download_root=settings.download_dir,
        max_concurrent=settings.max_concurrent_downloads,
    )
    storage = BotStorage(settings.db_path)

    logger.info("Bootstrap estensioni Mornye...")
    bootstrap_logs = await mornye.bootstrap_extensions()
    for line in bootstrap_logs:
        logger.info("  %s", line)

    bot = Bot(
        token=settings.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(build_router(settings, mornye, queue, storage))

    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Avvia il bot e mostra guida"),
            BotCommand(command="search", description="Cerca un brano per titolo"),
            BotCommand(command="discover", description="Top brani del momento"),
            BotCommand(command="history", description="Ultimi download"),
            BotCommand(command="favorites", description="I tuoi preferiti"),
            BotCommand(command="stats", description="Statistiche del bot"),
            BotCommand(command="extensions", description="Gestisci estensioni Mornye"),
            BotCommand(command="status", description="Stato bot, provider e coda"),
        ]
    )

    logger.info("Mornye Telegram Bot avviato in polling.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
