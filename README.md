# Mornye Telegram Music Bot

Bot Telegram standalone in Docker basato su **[Mornye-Python](https://github.com/mornyeapp/Mornye-Python)** e **[Mornye-Extension](https://github.com/mornyeapp/Mornye-Extension)** (`.sflx` JS + Python con Node.js e FFmpeg integrati).

## Funzionalità

1. **Ricerca per titolo** (scrivi direttamente il titolo in chat o usa `/search <titolo>`, oppure incolla un link Spotify/Tidal/Qobuz/Deezer/ecc.)
2. **Ricerca paginata** — ⬅️ ➡️ tra le pagine di risultati
3. **Selezione della canzone** dai pulsanti inline
4. **Selezione del provider** (`Auto`, `Tidal`, `Qobuz`, `Deezer` e qualsiasi estensione installata da `Mornye-Extension`)
5. **Selezione della qualità** (`HI-RES`, `LOSSLESS`, `HIGH`, `STANDARD`)
6. **Invio diretto del file audio in chat** (con titolo, artista, copertina, conversione automatica in MP3 320kbps se il file supera il limite di 50 MB di Telegram, e pulizia automatica dei file temporanei sulla VPS)
7. **Testo del brano** — lyric sincronizzati `.lrc` (o `.txt`) da LRCLIB, inviati insieme all'audio
8. **Preferiti** — ⭐ salva un brano e riscaricalo con un tap da `/favorites`
9. **Cronologia** — `/history` con gli ultimi download e 🔁 per riscaricarli
10. **Scopri** — `/discover` con la classifica Deezer del momento
11. **Modalità inline** — `@nomebot titolo` in qualsiasi chat
12. **Statistiche** — `/stats` con download, utenti, artisti più scaricati e uptime

---

## Avvio rapido sulla VPS

```bash
cp .env.example .env
nano .env   # inserisci TELEGRAM_BOT_TOKEN e ALLOWED_USER_IDS
docker compose up -d --build
```

Controlla i log:
```bash
docker compose logs -f bot
```

---

## Comandi Telegram

| Comando | Descrizione |
| --- | --- |
| *(scrivi un titolo)* | Cerca brani (paginati) → scegli canzone → provider → qualità → ricevi il file audio |
| *(incolla un link)* | Scegli provider → qualità → ricevi il file audio (titolo/artista letti dai tag del file) |
| `/search <titolo>` | Cerca un brano per titolo |
| `/discover` | Top brani del momento (classifica Deezer) |
| `/history` | Ultimi 10 download, con 🔁 per riscaricarli |
| `/favorites` | Preferiti salvati, con 🔁 download e 🗑 rimozione |
| `/stats` | Statistiche del bot |
| `/whoami` | Mostra il tuo ID Telegram e se sei autorizzato |
| `/extensions` | Catalogo `Mornye-Extension` con installazione/aggiornamento con un tap |
| `/ext_install <id>` | Installa un'estensione specifica (es. `/ext_install tidal-web`) |
| `/status` | Stato provider, estensioni installate, coda e spazio disco |

### Variabili d'ambiente utili

| Variabile | Default | Descrizione |
| --- | --- | --- |
| `SEND_LYRICS` | `true` | Invia il file `.lrc`/`.txt` insieme all'audio (LRCLIB, nessuna API key) |
| `BOT_DB_PATH` | `~/.mornye/bot.sqlite3` | Database SQLite per cronologia/preferiti/statistiche |
