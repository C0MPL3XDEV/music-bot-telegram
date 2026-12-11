#!/usr/bin/env sh
# Avvia un display X virtuale e poi esegue il comando del container.
#
# Serve perche' il solver Turnstile di Mornye apre un Chromium non-headless:
# senza un server X il browser non parte (FileNotFoundError: 'Xvfb' se il
# binario manca del tutto, FailedToStartBrowser se il display non risponde).
set -e

mkdir -p /tmp/.X11-unix 2>/dev/null || true
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 2>/dev/null || true

Xvfb :99 -screen 0 1280x900x24 -ac +extension GLX +render -noreset >/dev/null 2>&1 &
export DISPLAY=:99

# Attende che il socket X sia pronto (max ~5s). Se non lo e', il solver
# provera' comunque ad avviarne uno suo alla prima verifica.
i=0
while [ ! -S /tmp/.X11-unix/X99 ] && [ "$i" -lt 50 ]; do
    sleep 0.1
    i=$((i + 1))
done

exec "$@"
