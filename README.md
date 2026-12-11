# Mornye Telegram Music Bot

Bot Telegram standalone in Docker basato su **[Mornye-Python](https://github.com/mornyeapp/Mornye-Python)** e **[Mornye-Extension](https://github.com/mornyeapp/Mornye-Extension)** (`.sflx` JS + Python con Node.js e FFmpeg integrati).

## Funzionalità

1. **Ricerca per titolo** (scrivi direttamente il titolo in chat o usa `/search <titolo>`, oppure incolla un link Spotify/Tidal/Qobuz/Deezer/ecc.)
2. **Selezione della canzone** dai pulsanti inline
3. **Selezione del provider** (`Auto`, `Tidal`, `Qobuz`, `Deezer` e qualsiasi estensione installata da `Mornye-Extension`)
4. **Selezione della qualità** (`HI-RES`, `LOSSLESS`, `HIGH`, `STANDARD`)
5. **Invio diretto del file audio in chat** (con titolo, artista, copertina, conversione automatica in MP3 320kbps se il file supera il limite di 50 MB di Telegram, e pulizia automatica dei file temporanei sulla VPS)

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
| *(scrivi un titolo)* | Cerca brani → scegli canzone → provider → qualità → ricevi il file audio |
| *(incolla un link)* | Scegli provider → qualità → ricevi il file audio |
| `/search <titolo>` | Cerca un brano per titolo |
| `/extensions` | Catalogo `Mornye-Extension` con installazione/aggiornamento con un tap |
| `/ext_install <id>` | Installa un'estensione specifica (es. `/ext_install tidal-web`) |
| `/status` | Stato provider, estensioni installate, coda e spazio disco |
