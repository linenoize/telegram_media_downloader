"""Per-channel audit — enrich indexed channels with membership / liveness data.

Builds the ``channel_meta`` table consumed by the cleanup dashboard. For every
channel that is either in your current dialog list OR present in the search
index, this records whether you are still a member, whether the channel is
DEAD (gone private, you left / were kicked, deactivated, invalid), how active
it is, unread counts and storage.

READ ONLY: the audit only calls ``client.get_dialogs()`` and
``client.get_chat()``. It never joins, leaves, or otherwise mutates anything on
Telegram. It must run on the asyncio loop thread (same thread as the indexer)
so it can share ``db.conn`` safely.
"""

import asyncio
import logging
from datetime import datetime, timezone

logger = logging.getLogger("search.channel_audit")


# ---------------------------------------------------------------------------
# Dead-reason vocabulary
# ---------------------------------------------------------------------------
# These strings are written verbatim into channel_meta.dead_reason so the
# dashboard can group / label channels. Keep them stable.
DEAD_REASONS = {
    "private": "private",            # ChannelPrivate — gone private / no access
    "left": "left",                  # UserNotParticipant — you left / were kicked
    "deactivated": "deactivated",    # chat.is_deactivated — migrated / closed
    "invalid": "invalid",            # PeerIdInvalid / ChannelInvalid / bad username
    "banned": "banned",             # you were banned from the chat
    "admin_required": "admin_required",  # accessible but needs admin (still member)
    "unknown": "unknown",            # anything we could not classify
}


# Defensive imports — kurigram is a pyrogram fork and the exact set of error
# classes can drift between versions. Import what exists; anything missing is
# matched later by ``type(e).__name__`` / message substring instead. Never let
# a missing symbol break the module at import time.
def _try_import(name):
    try:
        module = __import__("pyrogram.errors", fromlist=[name])
        return getattr(module, name, None)
    except Exception:  # pragma: no cover - import guard
        return None


FloodWait = _try_import("FloodWait")
ChannelPrivate = _try_import("ChannelPrivate")
ChatAdminRequired = _try_import("ChatAdminRequired")
UserNotParticipant = _try_import("UserNotParticipant")
PeerIdInvalid = _try_import("PeerIdInvalid")
ChannelInvalid = _try_import("ChannelInvalid")
UsernameNotOccupied = _try_import("UsernameNotOccupied")
UsernameInvalid = _try_import("UsernameInvalid")
UserBannedInChannel = _try_import("UserBannedInChannel")
ChatWriteForbidden = _try_import("ChatWriteForbidden")


def _is_instance(exc, cls) -> bool:
    """``isinstance`` that tolerates ``cls`` being None (symbol not imported)."""
    return cls is not None and isinstance(exc, cls)


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested with fakes)
# ---------------------------------------------------------------------------
def simplify_chat_type(chat_type) -> str:
    """Reduce a kurigram chat-type value to a short stable token.

    kurigram exposes ``chat.type`` as an enum whose ``str()`` looks like
    ``"ChatType.CHANNEL"``. We keep the last dotted token (``"CHANNEL"``) so the
    dashboard gets ``CHANNEL`` / ``SUPERGROUP`` / ``GROUP`` / ``PRIVATE`` /
    ``BOT`` rather than the verbose form. Empty / falsy input -> ``""``.
    """
    if not chat_type:
        return ""
    text = str(chat_type)
    # Strip an enum prefix like "ChatType.CHANNEL" -> "CHANNEL".
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    return text.strip()


def classify_exception(exc: BaseException) -> dict:
    """Map an exception raised by ``client.get_chat`` to an audit verdict.

    Returns a dict with three keys:
      * ``is_member``  (0/1) — best guess at whether you can still reach it.
      * ``is_dead``    (0/1) — whether the channel should be flagged dead.
      * ``dead_reason`` (str) — one of ``DEAD_REASONS`` (``""`` if not dead).

    Detection is layered so it works even when a specific error class is absent
    in the installed kurigram build: first try ``isinstance`` against whatever
    we managed to import, then fall back to matching the exception class name
    and message text. This is intentionally generous because it runs against a
    live account where odd errors do occur.
    """
    name = type(exc).__name__
    text = f"{name} {exc}".upper()

    # ChatAdminRequired — you ARE still a member, the channel is alive, you just
    # lack admin for whatever the probe attempted. Treat as healthy.
    if _is_instance(exc, ChatAdminRequired) or "ADMIN" in name.upper() \
            or "CHAT_ADMIN_REQUIRED" in text:
        return {"is_member": 1, "is_dead": 0,
                "dead_reason": DEAD_REASONS["admin_required"]}

    # ChannelPrivate — gone private / you have no access path anymore.
    if _is_instance(exc, ChannelPrivate) or "CHANNEL_PRIVATE" in text \
            or name == "ChannelPrivate":
        return {"is_member": 0, "is_dead": 1,
                "dead_reason": DEAD_REASONS["private"]}

    # UserNotParticipant — you left or were kicked.
    if _is_instance(exc, UserNotParticipant) or "USER_NOT_PARTICIPANT" in text \
            or name == "UserNotParticipant":
        return {"is_member": 0, "is_dead": 1,
                "dead_reason": DEAD_REASONS["left"]}

    # Banned from the channel.
    if _is_instance(exc, UserBannedInChannel) or "USER_BANNED" in text \
            or "BANNED_IN_CHANNEL" in text:
        return {"is_member": 0, "is_dead": 1,
                "dead_reason": DEAD_REASONS["banned"]}

    # Invalid peer / channel / username — the entity no longer resolves.
    if (
        _is_instance(exc, PeerIdInvalid)
        or _is_instance(exc, ChannelInvalid)
        or _is_instance(exc, UsernameNotOccupied)
        or _is_instance(exc, UsernameInvalid)
        or "PEER_ID_INVALID" in text
        or "CHANNEL_INVALID" in text
        or "USERNAME_NOT_OCCUPIED" in text
        or "USERNAME_INVALID" in text
    ):
        return {"is_member": 0, "is_dead": 1,
                "dead_reason": DEAD_REASONS["invalid"]}

    # Anything else — flag dead but tagged unknown so it can be reviewed.
    return {"is_member": 0, "is_dead": 1, "dead_reason": DEAD_REASONS["unknown"]}


def _dialog_to_meta(dialog) -> tuple:
    """Extract ``(chat_id, meta_dict)`` from a dialog, defensively.

    Everything is pulled via ``getattr`` because kurigram field names vary. The
    returned meta dict carries the live-membership snapshot for this chat.
    Returns ``(None, None)`` if the dialog has no usable chat id.
    """
    chat = getattr(dialog, "chat", None)
    if chat is None:
        return None, None

    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        return None, None

    title = (
        getattr(chat, "title", None)
        or getattr(chat, "first_name", None)
        or str(chat_id)
    )
    username = getattr(chat, "username", "") or ""
    chat_type = simplify_chat_type(getattr(chat, "type", ""))
    member_count = getattr(chat, "members_count", 0) or 0
    unread_count = getattr(dialog, "unread_messages_count", 0) or 0

    # archived: a chat in the Archived folder reports folder_id == 1. Some
    # builds also surface a boolean directly on the dialog. Best-effort; default
    # 0 (see module docstring / caveats). chat.archived is checked first because
    # kurigram exposes it on the Chat for archived dialogs.
    archived = 0
    if getattr(chat, "archived", False) or getattr(dialog, "archived", False):
        archived = 1
    elif (getattr(chat, "folder_id", 0) or 0) == 1:
        archived = 1

    # muted: best-effort from notification settings. kurigram's
    # ChatNotifications exposes ``mute_until`` (a datetime in the future when
    # muted) and/or a boolean. Fall back to a direct flag. Default 0.
    muted = 0
    notif = getattr(chat, "notification_settings", None) \
        or getattr(dialog, "notification_settings", None)
    if notif is not None:
        if getattr(notif, "muted", False):
            muted = 1
        else:
            mute_until = getattr(notif, "mute_until", None)
            if mute_until:
                try:
                    now = datetime.now(timezone.utc)
                    mu = mute_until
                    if getattr(mu, "tzinfo", None) is None:
                        mu = mu.replace(tzinfo=timezone.utc)
                    if mu > now:
                        muted = 1
                except Exception:
                    muted = 0
    elif getattr(chat, "is_muted", False) or getattr(dialog, "is_muted", False):
        muted = 1

    meta = {
        "title": title,
        "username": username,
        "chat_type": chat_type,
        "member_count": member_count,
        "unread_count": unread_count,
        "archived": archived,
        "muted": muted,
    }
    return chat_id, meta


async def _probe_channel(client, channel_id: int):
    """Probe one channel via ``get_chat``, returning an audit verdict dict.

    Used for channels that are indexed but NOT in the current dialog list. The
    returned dict always carries ``is_member`` / ``is_dead`` / ``dead_reason``
    and, when reachable, ``title`` / ``username`` / ``chat_type`` /
    ``member_count``. Handles FloodWait with a single retry. Never raises.
    """
    attempts = 0
    while True:
        attempts += 1
        try:
            chat = await client.get_chat(channel_id)
            result = {
                "is_member": 1,
                "is_dead": 0,
                "dead_reason": "",
                "title": (
                    getattr(chat, "title", None)
                    or getattr(chat, "first_name", None)
                    or str(channel_id)
                ),
                "username": getattr(chat, "username", "") or "",
                "chat_type": simplify_chat_type(getattr(chat, "type", "")),
                "member_count": getattr(chat, "members_count", 0) or 0,
            }
            # A deactivated chat is reachable but dead (migrated / closed).
            if getattr(chat, "is_deactivated", False):
                result["is_dead"] = 1
                result["dead_reason"] = DEAD_REASONS["deactivated"]
            return result
        except Exception as exc:  # noqa: BLE001 — deliberate catch-all
            # FloodWait: back off once, then retry; if it persists, give up
            # with an "unknown" verdict rather than aborting the whole audit.
            is_flood = _is_instance(exc, FloodWait) \
                or type(exc).__name__ == "FloodWait" \
                or "FLOOD_WAIT" in f"{exc}".upper()
            if is_flood and attempts == 1:
                wait = getattr(exc, "value", None) or 5
                try:
                    wait = int(wait)
                except Exception:
                    wait = 5
                logger.warning(
                    "FloodWait probing channel %s — sleeping %ss then retrying",
                    channel_id, min(wait, 60),
                )
                await asyncio.sleep(min(wait, 60))
                continue
            if is_flood:
                logger.warning(
                    "FloodWait persists for channel %s — marking unknown",
                    channel_id,
                )
                return {"is_member": 0, "is_dead": 1,
                        "dead_reason": DEAD_REASONS["unknown"]}

            verdict = classify_exception(exc)
            if verdict["dead_reason"] == DEAD_REASONS["unknown"]:
                logger.warning(
                    "Unclassified error probing channel %s: %s: %s",
                    channel_id, type(exc).__name__, exc,
                )
            return verdict


async def run_audit(client, db, config: dict, progress=None) -> dict:
    """Audit indexed + currently-joined channels and write ``channel_meta``.

    Args:
        client: a connected pyrogram/kurigram client (user session).
        db: a live ``SearchDatabase`` (its ``db.conn`` is used directly; this
            coroutine must run on the asyncio loop thread).
        config: the parsed config dict (reserved for future tuning; the
            ``search`` sub-dict, if present, may carry an ``audit_probe_delay``).
        progress: optional ``callable(done, total)`` for UI progress.

    Returns:
        ``{"ok": True, "members": int, "dead": int, "total": int}`` on success,
        or ``{"ok": False, "error": str}`` on a fatal error.
    """
    try:
        search_cfg = (config or {}).get("search", {}) if isinstance(config, dict) else {}
        probe_delay = search_cfg.get("audit_probe_delay", 0.3)

        # --- Step 1: enumerate current membership via dialogs -------------
        current = {}
        try:
            async for dialog in client.get_dialogs():
                chat_id, meta = _dialog_to_meta(dialog)
                if chat_id is not None:
                    current[chat_id] = meta
        except Exception as exc:  # noqa: BLE001
            # Dialog enumeration failing is fatal — without it we cannot tell
            # membership and would mass-mislabel channels as dead.
            logger.error("Failed to enumerate dialogs: %s", exc, exc_info=True)
            return {"ok": False, "error": f"get_dialogs failed: {exc}"}

        logger.info("Audit: %d current dialogs", len(current))

        # --- Step 2: pull index-side facts --------------------------------
        stats = db.get_channel_stats()
        indexed_ids = set(db.get_indexed_channel_ids())

        # --- Step 3: build rows for the union of current + indexed --------
        all_ids = set(current.keys()) | indexed_ids
        to_probe = [cid for cid in indexed_ids if cid not in current]
        total = len(all_ids)
        done = 0
        rows = []
        n_member = 0
        n_dead = 0

        now_iso = datetime.now(timezone.utc).isoformat()

        def stat_for(cid):
            s = stats.get(cid, {})
            return (
                s.get("message_count", 0) or 0,
                s.get("last_message_date", "") or "",
                s.get("title", "") or "",
            )

        # 3a) Channels we are currently in — no probe needed (members are live).
        for cid, meta in current.items():
            msg_count, last_date, stat_title = stat_for(cid)
            row = {
                "channel_id": cid,
                "title": meta["title"] or stat_title or str(cid),
                "username": meta["username"],
                "chat_type": meta["chat_type"],
                "member_count": meta["member_count"],
                "unread_count": meta["unread_count"],
                "is_member": 1,
                "is_dead": 0,
                "dead_reason": "",
                "archived": meta["archived"],
                "muted": meta["muted"],
                "message_count": msg_count,
                "last_message_date": last_date,
                "last_probed": now_iso,
            }
            rows.append(row)
            n_member += 1
            done += 1
            if progress:
                try:
                    progress(done, total)
                except Exception:  # pragma: no cover - progress is advisory
                    pass

        # 3b) Channels indexed but not in dialogs — probe each via get_chat.
        for cid in to_probe:
            verdict = await _probe_channel(client, cid)
            msg_count, last_date, stat_title = stat_for(cid)
            row = {
                "channel_id": cid,
                "title": verdict.get("title") or stat_title or str(cid),
                "username": verdict.get("username", ""),
                "chat_type": verdict.get("chat_type", ""),
                "member_count": verdict.get("member_count", 0),
                "unread_count": 0,  # not in dialogs -> no unread snapshot
                "is_member": verdict.get("is_member", 0),
                "is_dead": verdict.get("is_dead", 0),
                "dead_reason": verdict.get("dead_reason", ""),
                "archived": 0,
                "muted": 0,
                "message_count": msg_count,
                "last_message_date": last_date,
                "last_probed": now_iso,
            }
            rows.append(row)
            if row["is_member"]:
                n_member += 1
            if row["is_dead"]:
                n_dead += 1
            done += 1
            if progress:
                try:
                    progress(done, total)
                except Exception:  # pragma: no cover - progress is advisory
                    pass

            # Gentle pacing between probes to avoid floods.
            if probe_delay and probe_delay > 0:
                await asyncio.sleep(probe_delay)

        # --- Step 4: persist ----------------------------------------------
        db.replace_channel_meta(rows)

        logger.info(
            "Audit complete: %d members, %d dead, %d total channels",
            n_member, n_dead, len(rows),
        )

        # --- Step 5: summary ----------------------------------------------
        return {"ok": True, "members": n_member, "dead": n_dead,
                "total": len(rows)}

    except Exception as exc:  # noqa: BLE001 — top-level safety net
        logger.error("Audit failed: %s", exc, exc_info=True)
        return {"ok": False, "error": str(exc)}
