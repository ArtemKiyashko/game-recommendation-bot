import pytest

from gamebot.config import parse_allowed_chat_ids


def test_parse_allowed_chat_ids_supports_groups_and_private_chats() -> None:
    assert parse_allowed_chat_ids(" -1001234567890, 123456789, -1001234567890 ") == frozenset(
        {-1001234567890, 123456789}
    )


def test_empty_allowlist_denies_all_chats() -> None:
    assert parse_allowed_chat_ids("") == frozenset()


@pytest.mark.parametrize("value", ["not-an-id", "0"])
def test_invalid_allowlist_value_fails_explicitly(value: str) -> None:
    with pytest.raises(ValueError):
        parse_allowed_chat_ids(value)
