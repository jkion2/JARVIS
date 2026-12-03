# Deployment

Two machines, both on my Tailscale network:

| Machine | Runs | How it's kept running |
|---|---|---|
| Always-on laptop (Ubuntu) | Discord bot, brain, memory, reminders, alerts, briefing, brain API | `jarvis.service`, a systemd user service |
| GPU PC (Windows 11 + WSL Ubuntu) | Ollama (the LLM), voice server (Whisper + Qwen3-TTS) | Ollama's own tray app; `voice-wsl.sh` via a scheduled task at log-on |

## Laptop
```bash
git clone https://github.com/jkion2/JARVIS ~/JARVIS && cd ~/JARVIS
uv sync --no-dev --frozen
cp deploy/jarvis.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now jarvis
sudo loginctl enable-linger $USER                                 # run without a login
sudo tailscale serve --bg --https=8443 http://127.0.0.1:8766      # brain API, tailnet only
```
Update: `git pull && uv sync --no-dev --frozen && systemctl --user restart jarvis`.
Logs: `journalctl --user -u jarvis -f`.

## GPU PC
Voice runs in WSL because Windows Smart App Control blocks PyTorch's DLLs.
```bash
# inside WSL
git clone https://github.com/jkion2/JARVIS ~/JARVIS && cd ~/JARVIS
uv sync --no-dev --extra voice --frozen
chmod +x deploy/voice-wsl.sh
```
Start it at Windows log-on, with no window (PowerShell):
```powershell
$a = New-ScheduledTaskAction -Execute "conhost.exe" -Argument "--headless wsl.exe -d Ubuntu -- /home/<user>/JARVIS/deploy/voice-wsl.sh"
Register-ScheduledTask -TaskName "JARVIS voice" -Action $a -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME)
```
Then publish it to the tailnet: `tailscale serve --bg 8765`. Logs: `~/JARVIS/voice.log` in WSL.

Ollama must accept connections from the tailnet only: `OLLAMA_HOST=0.0.0.0:11434` plus an
inbound firewall rule for `ollama.exe`, TCP 11434, remote address `100.64.0.0/10`.
