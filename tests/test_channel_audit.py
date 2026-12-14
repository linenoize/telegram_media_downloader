"""Unit tests for the pure helpers in search.channel_audit.

These tests only exercise the synchronous, client-free helpers
(``simplify_chat_type``, ``classify_exception`` and ``_dialog_to_meta``) using
fakes. They never require a real pyrogram client or network access.
"""

from datetime import datetime, timedelta, timezone

import pytest

from search.channel_audit import (
    DEAD_REASONS,
    classify_exception,
    simplify_chat_type,
    _dialog_to_meta,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class FakeChat:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


class FakeDialog:
    def __init__(self, chat=None, **kw):
        self.chat = chat
        for k, v in kw.items():
            setattr(self, k, v)


class FakeEnumType:
    """Mimics an enum value whose str() is like 'ChatType.CHANNEL'."""

    def __init__(self, text):
        self._text = text

    def __str__(self):
        return self._text


# ---------------------------------------------------------------------------
# simplify_chat_type
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "value,expected",
    [
        (FakeEnumType("ChatType.CHANNEL"), "CHANNEL"),
        (FakeEnumType("ChatType.SUPERGROUP"), "SUPERGROUP"),
        (FakeEnumType("ChatType.PRIVATE"), "PRIVATE"),
        ("ChatType.GROUP", "GROUP"),
        ("CHANNEL", "CHANNEL"),
        ("", ""),
        (None, ""),
        (0, ""),
    ],
)
def test_simplify_chat_type(value, expected):
    assert simplify_chat_type(value) == expected


# ---------------------------------------------------------------------------
# classify_exception
# ---------------------------------------------------------------------------
def _make_named_exc(name, message=""):
    """Create an exception instance whose class name is exactly ``name``."""
    cls = type(name, (Exception,), {})
    return cls(message)


def test_classify_channel_private():
    exc = _make_named_exc("ChannelPrivate", "CHANNEL_PRIVATE")
    v = classify_exception(exc)
    assert v["is_member"] == 0
    assert v["is_dead"] == 1
    assert v["dead_reason"] == DEAD_REASONS["private"]


def test_classify_user_not_participant_by_message():
    # Class name unknown, but message carries the RPC string.
    exc = _make_named_exc("RPCError", "USER_NOT_PARTICIPANT")
    v = classify_exception(exc)
    assert v["is_member"] == 0
    assert v["is_dead"] == 1
    assert v["dead_reason"] == DEAD_REASONS["left"]


def test_classify_admin_required_is_alive():
    exc = _make_named_exc("ChatAdminRequired", "CHAT_ADMIN_REQUIRED")
    v = classify_exception(exc)
    assert v["is_member"] == 1
    assert v["is_dead"] == 0
    assert v["dead_reason"] == DEAD_REASONS["admin_required"]


@pytest.mark.parametrize(
    "name,message",
    [
        ("PeerIdInvalid", "PEER_ID_INVALID"),
        ("ChannelInvalid", "CHANNEL_INVALID"),
        ("UsernameNotOccupied", "USERNAME_NOT_OCCUPIED"),
        ("UsernameInvalid", "USERNAME_INVALID"),
    ],
)
def test_classify_invalid(name, message):
    v = classify_exception(_make_named_exc(name, message))
    assert v["is_member"] == 0
    assert v["is_dead"] == 1
    assert v["dead_reason"] == DEAD_REASONS["invalid"]


def test_classify_banned():
    exc = _make_named_exc("UserBannedInChannel", "USER_BANNED_IN_CHANNEL")
    v = classify_exception(exc)
    assert v["is_member"] == 0
    assert v["is_dead"] == 1
    assert v["dead_reason"] == DEAD_REASONS["banned"]


def test_classify_unknown_defaults_to_dead_unknown():
    exc = _make_named_exc("SomethingWeird", "totally unexpected")
    v = classify_exception(exc)
    assert v["is_member"] == 0
    assert v["is_dead"] == 1
    assert v["dead_reason"] == DEAD_REASONS["unknown"]


# ---------------------------------------------------------------------------
# _dialog_to_meta
# ---------------------------------------------------------------------------
def test_dialog_to_meta_basic_fields():
    chat = FakeChat(
        id=-100123,
        title="My Channel",
        username="mychan",
        type=FakeEnumType("ChatType.CHANNEL"),
        members_count=4200,
    )
    dialog = FakeDialog(chat=chat, unread_messages_count=7)
    cid, meta = _dialog_to_meta(dialog)
    assert cid == -100123
    assert meta["title"] == "My Channel"
    assert meta["username"] == "mychan"
    assert meta["chat_type"] == "CHANNEL"
    assert meta["member_count"] == 4200
    assert meta["unread_count"] == 7
    assert meta["archived"] == 0
    assert meta["muted"] == 0


def test_dialog_to_meta_title_fallback_to_first_name():
    chat = FakeChat(id=555, first_name="Alice", type=FakeEnumType("ChatType.PRIVATE"))
    cid, meta = _dialog_to_meta(FakeDialog(chat=chat))
    assert cid == 555
    assert meta["title"] == "Alice"


def test_dialog_to_meta_title_fallback_to_id():
    chat = FakeChat(id=999, type=FakeEnumType("ChatType.CHANNEL"))
    cid, meta = _dialog_to_meta(FakeDialog(chat=chat))
    assert meta["title"] == "999"


def test_dialog_to_meta_archived_via_folder_id():
    chat = FakeChat(id=1, type=FakeEnumType("ChatType.CHANNEL"), folder_id=1)
    _, meta = _dialog_to_meta(FakeDialog(chat=chat))
    assert meta["archived"] == 1


def test_dialog_to_meta_archived_via_flag():
    chat = FakeChat(id=1, type=FakeEnumType("ChatType.CHANNEL"), archived=True)
    _, meta = _dialog_to_meta(FakeDialog(chat=chat))
    assert meta["archived"] == 1


def test_dialog_to_meta_muted_via_mute_until_future():
    future = datetime.now(timezone.utc) + timedelta(days=30)
    notif = FakeChat(mute_until=future)
    chat = FakeChat(id=1, type=FakeEnumType("ChatType.CHANNEL"),
                    notification_settings=notif)
    _, meta = _dialog_to_meta(FakeDialog(chat=chat))
    assert meta["muted"] == 1


def test_dialog_to_meta_muted_via_past_mute_until_is_not_muted():
    past = datetime.now(timezone.utc) - timedelta(days=1)
    notif = FakeChat(mute_until=past)
    chat = FakeChat(id=1, type=FakeEnumType("ChatType.CHANNEL"),
                    notification_settings=notif)
    _, meta = _dialog_to_meta(FakeDialog(chat=chat))
    assert meta["muted"] == 0


def test_dialog_to_meta_muted_via_boolean():
    notif = FakeChat(muted=True)
    chat = FakeChat(id=1, type=FakeEnumType("ChatType.CHANNEL"),
                    notification_settings=notif)
    _, meta = _dialog_to_meta(FakeDialog(chat=chat))
    assert meta["muted"] == 1


def test_dialog_to_meta_no_chat_returns_none():
    cid, meta = _dialog_to_meta(FakeDialog(chat=None))
    assert cid is None
    assert meta is None


def test_dialog_to_meta_missing_unread_defaults_zero():
    chat = FakeChat(id=1, title="x", type=FakeEnumType("ChatType.CHANNEL"))
    _, meta = _dialog_to_meta(FakeDialog(chat=chat))
    assert meta["unread_count"] == 0
    assert meta["member_count"] == 0
