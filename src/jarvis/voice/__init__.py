"""Live voice calls with JARVIS from a phone browser.

    phone mic ─PCM 16 kHz─▶ server.py ─▶ vad.py (when did they stop talking?)
                                         └▶ stt.py (Whisper, GPU) ─▶ Brain ─▶ text.py
    phone speaker ◀─PCM 24 kHz── tts.py (Kokoro) ◀── one sentence at a time ◀┘

stt.py and tts.py need the optional `voice` dependencies; everything else is stdlib +
aiohttp, so the tests run without a GPU.
"""
