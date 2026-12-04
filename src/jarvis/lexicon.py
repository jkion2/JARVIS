"""Sir's names: playlists, songs, servers, friends... the words speech-to-text gets wrong.

JARVIS learns them by itself: whenever it reads an app's window (Spotify's library, Discord's
servers and DMs), the item names go in here. Sir's corrections ("not All Reliable, Ol'
reliable") are kept as aliases. Then:
  * misheard words are matched to the nearest real name ("All Reliable" -> "Ol' reliable");
  * the voice server asks Whisper to expect these names, so it hears them right to begin with.

Stored in the key-value table as JSON; nothing here is secret.
"""

import json
import re
import time
from difflib import SequenceMatcher
from typing import Any

from jarvis.memory import Database

KEY = "lexicon"
MAX_NAMES = 400
MATCH_THRESHOLD = 0.72
# Item kinds whose names are things sir might ask for (not buttons like "Go back").
NAME_KINDS = ("DataItem", "ListItem", "TreeItem", "Hyperlink")
# Text Spotify/Discord append to an item's name.
TAIL = re.compile(
    r"\s*(?:[•·,(]|\b(?:Pinned )?(?:Playlist|Album|Artist|Podcast|Single|EP|Song|Server|"
    r"direct message|group message)\b).*$",
    re.IGNORECASE,
)
UI_WORDS = {
    "home", "search", "browse", "friends", "inbox", "help", "shop", "quests", "nitro",
    "settings", "library", "your library", "create", "more", "message requests",
    "direct messages", "skip to main content", "now playing view", "queue", "lyrics",
    "show all", "recents", "go back", "go forward", "download", "install app", "playlists",
    "by spotify", "made for you", "artists", "albums", "podcasts", "podcasts & shows",
}  # fmt: skip
# Words of the request itself, not of a name: a misheard name doesn't start or end with them.
COMMAND_WORDS = {
    "play", "open", "pause", "skip", "start", "put", "on", "in", "with", "to", "the", "my",
    "a", "an", "me", "some", "up", "for", "of", "and", "is", "what", "whats", "which",
    "currently", "now", "spotify", "discord", "slack", "teams", "playlist", "playlists",
    "song", "songs", "album", "server", "channel", "dm", "dms", "music", "jarvis", "please",
    "just", "it", "that", "this", "can", "you", "chat", "messages",
}  # fmt: skip


def normalize(text: str) -> str:
    """Lowercase, no punctuation; also the sounds Whisper confuses ("ol'" vs "all")."""
    text = re.sub(r"[^a-z0-9 ]+", "", text.lower().replace("-", " "))
    return " ".join(text.split())


def clean_name(raw: str) -> str | None:
    """'Ol' reliable Playlist • Alvin!' -> "Ol' reliable"; None for UI noise."""
    name = TAIL.sub("", raw.strip()).strip(" -–")
    name = re.sub(r"^(?:Play|Pause)\s+", "", name)
    if not 2 <= len(name) <= 40 or normalize(name) in UI_WORDS or not normalize(name):
        return None
    if re.search(r"\d{1,2}:\d{2}", name):  # timestamps ("1:18 PMWednesday")
        return None
    if re.fullmatch(r"\d+( mentions?)?", name, re.IGNORECASE):  # unread counters
        return None
    return name


def names_from_elements(elements: str) -> list[str]:
    """Names worth remembering from a ui_elements listing ("[3] DataItem: Ol' reliable ...")."""
    found = []
    for line in elements.splitlines():
        match = re.match(r"^\[\d+\] (\w+): (.+)$", line)
        if match and match.group(1) in NAME_KINDS:
            name = clean_name(match.group(2))
            if name and name not in found:
                found.append(name)
    return found


def clean_names(raw: list[str]) -> list[str]:
    """clean_name over a list, dropping noise and duplicates."""
    out: list[str] = []
    for item in raw:
        name = clean_name(item)
        if name and name not in out:
            out.append(name)
    return out


def similarity(a: str, b: str) -> float:
    """0..1, also ignoring spaces ("valley shit" vs "valorshit")."""
    a, b = normalize(a), normalize(b)
    joined = SequenceMatcher(None, a.replace(" ", ""), b.replace(" ", "")).ratio()
    return max(SequenceMatcher(None, a, b).ratio(), joined)


class Lexicon:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def _load(self) -> dict[str, Any]:
        raw = await self.db.kv_get(KEY)
        data = json.loads(raw) if raw else {}
        data.setdefault("names", {})  # name -> last seen (unix time)
        data.setdefault("aliases", {})  # normalized misheard phrase -> name
        return data

    async def _save(self, data: dict[str, Any]) -> None:
        names = sorted(data["names"].items(), key=lambda kv: kv[1], reverse=True)[:MAX_NAMES]
        data["names"] = dict(names)
        await self.db.kv_set(KEY, json.dumps(data, ensure_ascii=False))

    async def add_names(self, names: list[str]) -> None:
        if not names:
            return
        data = await self._load()
        now = int(time.time())
        for name in names:
            data["names"][name] = now
        await self._save(data)

    async def learn(self, heard: str, means: str) -> None:
        """Sir's correction: when speech-to-text says `heard`, he means `means`."""
        data = await self._load()
        data["aliases"][normalize(heard)] = means
        data["names"][means] = int(time.time())
        await self._save(data)

    async def names(self) -> list[str]:
        return list((await self._load())["names"])

    async def resolve(self, text: str, extra: list[str] | None = None) -> list[tuple[str, str]]:
        """(phrase in text, the real name it probably means), best first. Exact mentions of a
        known name are skipped (nothing to fix)."""
        data = await self._load()
        known = list(dict.fromkeys([*(extra or []), *data["names"]]))
        words = normalize(text).split()
        exact = {normalize(n) for n in known}
        out: list[tuple[float, str, str]] = []
        for size in range(4, 0, -1):
            for i in range(len(words) - size + 1):
                phrase = " ".join(words[i : i + size])
                if phrase in data["aliases"]:
                    out.append((2.0, phrase, data["aliases"][phrase]))
                    continue
                if len(phrase) < 4 or phrase in exact:  # already a real name: nothing to fix
                    continue
                edge = phrase.split()
                if edge[0] in COMMAND_WORDS or edge[-1] in COMMAND_WORDS:
                    continue
                for name in known:
                    n = normalize(name)
                    if n == phrase or abs(len(n) - len(phrase)) > max(4, len(n) // 2):
                        continue
                    score = similarity(phrase, name)
                    if score >= MATCH_THRESHOLD:
                        out.append((score + 0.05 * size, phrase, name))  # longer phrases win ties
        out.sort(key=lambda t: -t[0])
        seen: set[str] = set()
        result = []
        for _score, phrase, name in out:
            if name not in seen and normalize(name) not in normalize(text):
                seen.add(name)
                result.append((phrase, name))
        return result[:3]

    async def correct(self, text: str, extra: list[str] | None = None) -> str:
        """The text with misheard names replaced by the real ones ("play All Reliable" ->
        "play Ol' reliable"). Done in code: a small model shown a hint often ignores it."""
        for phrase, name in await self.resolve(text, extra):
            words = [re.escape(w) for w in phrase.split()]
            pattern = r"(?<![\w'])" + r"[\W_]*".join(words) + r"(?![\w'])"
            text = re.sub(pattern, lambda _m, n=name: n, text, count=1, flags=re.IGNORECASE)
        return text

    async def hint(self, text: str, extra: list[str] | None = None) -> str:
        """A line for a prompt: what misheard phrases probably mean."""
        matches = await self.resolve(text, extra)
        return "; ".join(f"'{p}' probably means '{n}'" for p, n in matches)
