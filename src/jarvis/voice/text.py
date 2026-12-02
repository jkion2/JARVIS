"""Turn a chat reply into text that sounds right when read aloud."""

import re

_EMOJI = re.compile("[🀀-🫿☀-➿️‍]")
_ABBREVIATIONS = ("mr.", "mrs.", "ms.", "dr.", "st.", "vs.", "e.g.", "i.e.", "etc.")
MIN_CHUNK = 12  # merge tiny sentences ("Sure.") into the next: fewer TTS calls, smoother audio
MAX_CHUNK = 250
# The first chunk is cut short at a comma: it plays while the rest is synthesized, so the
# reply starts sooner.
FIRST_CHUNK = 60


def speakable(text: str) -> str:
    """Strip Markdown, links and emoji; join lines into sentences."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"https?://\S+", "a link", text)
    text = re.sub(r"^\s*(?:[-•*]|\d+\.)\s+", "", text, flags=re.M)  # list bullets
    text = re.sub(r"[*~#>|]+", "", text)
    text = text.replace("_", " ").replace("–", " to ").replace("—", ", ")
    text = _EMOJI.sub("", text)
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if line:
            lines.append(line if line[-1] in ".!?:;," else line + ".")
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def split_sentences(text: str) -> list[str]:
    """Split into chunks for TTS, so the first sentence can play while the rest is made."""
    pieces = [p for p in re.split(r"(?<=[.!?])\s+", text) if p]
    merged: list[str] = []
    for piece in pieces:
        if merged and (len(merged[-1]) < MIN_CHUNK or merged[-1].lower().endswith(_ABBREVIATIONS)):
            merged[-1] += " " + piece
        else:
            merged.append(piece)
    chunks: list[str] = []
    for sentence in merged:
        while len(sentence) > (limit := FIRST_CHUNK if not chunks else MAX_CHUNK):
            cut = sentence.find(", ", MIN_CHUNK) if not chunks else sentence.rfind(", ", 0, limit)
            if not chunks and cut == -1:
                break  # no comma to cut at: speak the first sentence whole
            cut = cut + 1 if cut > 0 else limit
            chunks.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if sentence:
            chunks.append(sentence)
    return chunks
