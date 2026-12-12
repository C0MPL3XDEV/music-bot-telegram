from __future__ import annotations

import asyncio
import html
import logging
import shutil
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
    Message,
)
from dotenv import load_dotenv

from .config import Settings
from .mornye_service import MornyeService, SearchItem
from .queue_manager import DownloadQueueManager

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


def build_router(
    settings: Settings,
    mornye: MornyeService,
    queue: DownloadQueueManager,
) -> Router:
    router = Router()
    track_cache = LRUCache(maxsize=300)

    def _authorized(user_id: Optional[int]) -> bool:
        return user_id is not None and settings.is_allowed(user_id)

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
            await status_msg.edit_text(
                f"📤 Invio {len(result.files)} file audio su Telegram...\n"
                f"<b>{_esc(label)}</b>"
            )
            thumb = await _fetch_cover_bytes(item.cover_url)

            for audio_path in result.files:
                if message.bot:
                    await message.bot.send_chat_action(
                        chat_id=message.chat.id, action=ChatAction.UPLOAD_VOICE
                    )

                send_path, note = await mornye.ensure_telegram_size(audio_path)
                size_mb = send_path.stat().st_size / (1024 * 1024)
                ext_label = send_path.suffix.lstrip(".").upper()
                caption = (
                    f"🎵 <b>{_esc(item.title)}</b> — {_esc(item.artist)}\n"
                    f"Provider: <code>{_esc(provider_label)}</code> | "
                    f"Qualità: <code>{_esc(quality)}</code> ({ext_label}, {size_mb:.1f} MB)"
                )
                if note:
                    caption += f"\nℹ️ {_esc(note)}"

                await message.answer_audio(
                    audio=FSInputFile(send_path),
                    caption=caption,
                    title=item.title or audio_path.stem,
                    performer=item.artist or None,
                    duration=item.duration_sec or None,
                    thumbnail=thumb,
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

    async def _render_search(target: Message, query: str) -> None:
        wait_msg = await target.answer(f"🔎 Cerco: <b>{_esc(query)}</b>...")

        try:
            items = await mornye.search(query, limit=8)
        except Exception as exc:
            await wait_msg.edit_text(f"❌ Errore ricerca: <code>{_esc(str(exc))}</code>")
            return

        if not items:
            await wait_msg.edit_text(f"Nessun brano trovato per <b>{_esc(query)}</b>.")
            return

        lines = [f"🎵 Risultati per <b>{_esc(query)}</b> — seleziona la canzone:\n"]
        buttons: List[List[InlineKeyboardButton]] = []

        for idx, item in enumerate(items, start=1):
            token = uuid.uuid4().hex[:8]
            track_cache.put(token, item)
            dur = _fmt_duration(item.duration_sec)
            dur_str = f" [{dur}]" if dur else ""
            lines.append(
                f"{idx}. <b>{_esc(item.title)}</b> — {_esc(item.artist)}{dur_str}"
            )
            btn_text = f"{idx}. {item.title[:28]} — {item.artist[:18]}"
            buttons.append(
                [InlineKeyboardButton(text=btn_text, callback_data=f"sel:{token}")]
            )

        await wait_msg.edit_text(
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )

    # ------------------------------------------------------------------
    # Comandi base
    # ------------------------------------------------------------------
    @router.message(Command("start", "help"))
    async def cmd_start(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            await message.answer("⛔ Non sei autorizzato a usare questo bot.")
            return

        text = (
            "🎧 <b>Mornye Music Bot</b>\n\n"
            "Cerca un brano per titolo, scegli <b>provider</b> e <b>qualità</b> "
            "e ricevi subito il file audio qui in chat!\n\n"
            "<b>Come usarlo:</b>\n"
            "1. Scrivi direttamente il <b>titolo</b> (o usa <code>/search titolo</code>), "
            "oppure incolla un link (Spotify, Tidal, Qobuz, Deezer, ecc.)\n"
            "2. Tocca la canzone che vuoi\n"
            "3. Scegli il <b>provider</b> (Tidal, Qobuz, Deezer, Auto)\n"
            "4. Scegli la <b>qualità</b> (HI-RES, LOSSLESS, HIGH, STANDARD)\n\n"
            "<b>Comandi:</b>\n"
            "<code>/search &lt;titolo&gt;</code> — Cerca un brano\n"
            "<code>/extensions</code> — Gestisci estensioni Mornye\n"
            "<code>/ext_install &lt;id&gt;</code> — Installa un'estensione\n"
            "<code>/status</code> — Stato bot, estensioni e coda"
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

    logger.info("Bootstrap estensioni Mornye...")
    bootstrap_logs = await mornye.bootstrap_extensions()
    for line in bootstrap_logs:
        logger.info("  %s", line)

    bot = Bot(
        token=settings.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(build_router(settings, mornye, queue))

    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Avvia il bot e mostra guida"),
            BotCommand(command="search", description="Cerca un brano per titolo"),
            BotCommand(command="extensions", description="Gestisci estensioni Mornye"),
            BotCommand(command="status", description="Stato bot, provider e coda"),
        ]
    )

    logger.info("Mornye Telegram Bot avviato in polling.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
