FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DISPLAY=:99

# Node.js (richiesto dal bridge JS delle estensioni Mornye .sflx) + FFmpeg (tagging/audio)
# + Xvfb / Chromium: il solver Turnstile di Mornye (utilities.sflx -> solver.py)
#   lancia un Chromium VERO (non headless) dentro un display X virtuale.
#   Senza xvfb/chromium i download falliscono con:
#   FileNotFoundError: [Errno 2] No such file or directory: 'Xvfb'
# + procps: il solver usa `pkill` per terminare browser bloccati
# + tini: PID 1 che raccoglie i processi Chromium orfani (zombie)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    ffmpeg \
    flac \
    gnupg \
    tini \
    procps \
    xvfb \
    chromium \
    fonts-liberation \
    && mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
       | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_20.x nodistro main" \
       > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update && apt-get install -y --no-install-recommends nodejs \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY bot ./bot
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN chmod +x /usr/local/bin/docker-entrypoint.sh \
    && mkdir -p /downloads /root/.mornye

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]
CMD ["python", "-m", "bot.main"]
