"""Sir's names: learned from the screen and from corrections, used to fix misheard words."""

from jarvis.lexicon import Lexicon, clean_name, names_from_elements
from jarvis.memory import Database

SPOTIFY = """[13] DataItem: Liked Songs Pinned Playlist • Alvin!
[17] DataItem: Ol' reliable Playlist • Alvin!
[18] Button: Ol' reliable Playlist • Alvin!
[30] Hyperlink: David (direct message), Idle
[44] ListItem: 1:18 PMWednesday, December 2, 2026 1:18 PMI
[67] ListItem: valorshit
[3] Button: Home
[4] ListItem: Friends"""


def test_names_come_from_items_not_buttons_or_noise() -> None:
    assert names_from_elements(SPOTIFY) == ["Liked Songs", "Ol' reliable", "David", "valorshit"]
    assert clean_name("Play Me Porto Bonito") == "Me Porto Bonito"


async def test_misheard_names_resolve_to_real_ones(db: Database) -> None:
    lex = Lexicon(db)
    await lex.add_names(names_from_elements(SPOTIFY))
    assert await lex.resolve("play all reliable on spotify") == [("all reliable", "Ol' reliable")]
    assert ("valley shit", "valorshit") in await lex.resolve("open the valley shit server")
    assert await lex.resolve("open my DM with David") == []  # already a real name
    assert await lex.resolve("what's the weather") == []


async def test_corrections_are_remembered(db: Database) -> None:
    lex = Lexicon(db)
    await lex.learn("O-L hyphen reliable", "Ol' reliable")
    assert await lex.hint("play o l hyphen reliable") == (
        "'o l hyphen reliable' probably means 'Ol' reliable'"
    )
    assert "Ol' reliable" in await lex.names()


async def test_correct_rewrites_misheard_names(db: Database) -> None:
    lex = Lexicon(db)
    await lex.add_names(names_from_elements(SPOTIFY))
    assert await lex.correct("Play All Reliable in Spotify") == "Play Ol' reliable in Spotify"
    assert await lex.correct("Open the Valley shit discord server.") == (
        "Open the valorshit discord server."
    )
    assert await lex.correct("Open my DM with David") == "Open my DM with David"


async def test_request_words_are_not_names(db: Database) -> None:
    lex = Lexicon(db)
    await lex.add_names(["Playlists", "By Spotify", "Ol' reliable"])
    assert await lex.resolve("what playlist is currently on Spotify") == []
