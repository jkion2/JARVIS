from dataclasses import dataclass

from jarvis.bot import is_authorized, split_message

OWNER = 111


@dataclass
class Author:
    id: int
    bot: bool = False


def test_owner_dm_is_authorized() -> None:
    assert is_authorized(Author(OWNER), is_dm=True, allowed_user_id=OWNER)


def test_other_user_dm_is_rejected() -> None:
    assert not is_authorized(Author(222), is_dm=True, allowed_user_id=OWNER)


def test_owner_in_server_channel_is_rejected() -> None:
    assert not is_authorized(Author(OWNER), is_dm=False, allowed_user_id=OWNER)


def test_bot_with_owner_id_is_rejected() -> None:
    assert not is_authorized(Author(OWNER, bot=True), is_dm=True, allowed_user_id=OWNER)


def test_short_message_is_not_split() -> None:
    assert split_message("hello") == ["hello"]


def test_empty_message_gives_no_chunks() -> None:
    assert split_message("") == []


def test_long_message_splits_on_newlines_within_limit() -> None:
    text = "\n".join(["x" * 30] * 10)  # 10 lines of 30 chars
    chunks = split_message(text, limit=100)
    assert all(len(c) <= 100 for c in chunks)
    # Each chunk holds 3 whole lines (3*30 + 2 newlines = 92 chars); only the newline at
    # each cut point is dropped, so re-joining with "\n" restores the original exactly.
    assert "\n".join(chunks) == text
    assert len(chunks) == 4


def test_unbroken_text_is_hard_split() -> None:
    chunks = split_message("a" * 250, limit=100)
    assert [len(c) for c in chunks] == [100, 100, 50]
