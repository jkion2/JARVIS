"""Turn a chat reply into text that sounds right when read aloud."""

import re

_EMOJI = re.compile("[🀀-🫿☀-➿️‍]")
_ABBREVIATIONS = ("mr.", "mrs.", "ms.", "dr.", "st.", "vs.", "e.g.", "i.e.", "etc.")
MIN_CHUNK = 12  # merge tiny sentences ("Sure.") into the next: fewer TTS calls, smoother audio
MAX_CHUNK = 250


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


def speech_chunks(text: str, max_chars: int = 400) -> list[str]:
    """Group sentences into as few TTS calls as possible.

    Each TTS call picks its own pitch and pace, so speaking sentences separately sounded like
    different people taking turns (measured: ~40% more pitch jumping). One call per reply
    keeps the delivery coherent; only very long replies are split, at sentence boundaries.
    """
    chunks: list[str] = []
    for sentence in split_sentences(text):
        if chunks and len(chunks[-1]) + 1 + len(sentence) <= max_chars:
            chunks[-1] += " " + sentence
        else:
            chunks.append(sentence)
    return chunks


def split_sentences(text: str) -> list[str]:
    """Split into sentences: each is generated (streamed) while the previous one plays."""
    pieces = [p for p in re.split(r"(?<=[.!?])\s+", text) if p]
    merged: list[str] = []
    for piece in pieces:
        if merged and (len(merged[-1]) < MIN_CHUNK or merged[-1].lower().endswith(_ABBREVIATIONS)):
            merged[-1] += " " + piece
        else:
            merged.append(piece)
    chunks: list[str] = []
    for sentence in merged:
        while len(sentence) > MAX_CHUNK:
            cut = sentence.rfind(", ", 0, MAX_CHUNK)
            cut = cut + 1 if cut > 0 else MAX_CHUNK
            chunks.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if sentence:
            chunks.append(sentence)
    return chunks
