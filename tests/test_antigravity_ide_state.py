import base64
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from core.antigravity.models import AccountRecord, TokenData
from core.antigravity.protobuf_codec import (
    create_unified_topic_entry,
    decode_unified_state_topic_entries,
    encode_len_delim_field,
    encode_string_field,
    get_field,
)
from core.antigravity.writers import write_ide_state_db

KEY = "antigravityUnifiedStateSync.oauthToken"
CONTEXT = "authStateWithContextSentinelKey"
TOKEN = "oauthTokenInfoSentinelKey"
ACCOUNT = AccountRecord("id", "example@example.org", "Example", TokenData("new", "refresh", 2000000000))


def raw_entry(key: str, value: str) -> bytes:
    row = encode_string_field(1, value)
    return encode_len_delim_field(1, encode_string_field(1, key) + encode_len_delim_field(2, row))


def seed_topic(path: Path, topic: bytes) -> None:
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        con.execute("INSERT INTO ItemTable VALUES (?, ?)", (KEY, base64.b64encode(topic).decode("ascii")))


def read_topic(path: Path) -> bytes:
    with closing(sqlite3.connect(path)) as con:
        value = con.execute("SELECT value FROM ItemTable WHERE key=?", (KEY,)).fetchone()[0]
        return base64.b64decode(value, validate=True)


def test_switch_preserves_inline_auth_context(tmp_path: Path) -> None:
    path = tmp_path / "state.vscdb"
    context = raw_entry(CONTEXT, '{"state":"ready", "context":{"project":""}}')
    original = context + create_unified_topic_entry(TOKEN, b"old")
    seed_topic(path, original)

    for _ in range(2):
        write_ide_state_db(path, ACCOUNT)
        updated = read_topic(path)
        assert updated.startswith(context)
        entries = decode_unified_state_topic_entries(updated)
        assert [key for key, _ in entries] == [CONTEXT, TOKEN]
        assert get_field(entries[1][1], 1) == b"new"
        assert read_topic(tmp_path / "state.vscdb.account-switch.backup") == original
        original = updated


@pytest.mark.parametrize(("key", "value"), [(TOKEN, "{}"), (CONTEXT, "{broken"), (CONTEXT, "[]"), (CONTEXT, '{"a":NaN}'), (CONTEXT, '{"a":Infinity}')])
def test_invalid_topic_cannot_overwrite_state(tmp_path: Path, key: str, value: str) -> None:
    path = tmp_path / "state.vscdb"
    original = raw_entry(key, value)
    seed_topic(path, original)
    with pytest.raises(ValueError):
        write_ide_state_db(path, ACCOUNT)
    assert read_topic(path) == original
    assert not (tmp_path / "state.vscdb.account-switch.backup").exists()
