#!/usr/bin/env bash
# Runs the voice server inside WSL and restarts it if it ever exits.
# Started at Windows log-on by the "JARVIS voice" scheduled task (see deploy/README.md).
cd "$HOME/JARVIS" || exit 1
export HF_HUB_DISABLE_XET=1
while true; do
    .venv/bin/python -m jarvis.voice >>"$HOME/JARVIS/voice.log" 2>&1
    echo "$(date -Is) voice server exited ($?), restarting in 10 s" >>"$HOME/JARVIS/voice.log"
    sleep 10
done
