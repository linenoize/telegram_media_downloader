"""web ui for media download"""

import asyncio
import ipaddress
import logging
import os
import secrets
import socket
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlsplit

from flask import Flask, jsonify, render_template, request
from flask_login import LoginManager, UserMixin, login_required, login_user
from loguru import logger

import utils
from module.app import Application
from module.download_stat import (
    DownloadState,
    get_download_result,
    get_download_state,
    get_total_download_speed,
    set_download_state,
)
from utils.crypto import AesBase64
from utils.format import format_byte

log = logging.getLogger("werkzeug")
log.setLevel(logging.ERROR)

_flask_app = Flask(__name__)
_web_app: Optional[Application] = None

# Signs the login cookie. Random per start: a fixed key would let anyone forge one.
_flask_app.secret_key = secrets.token_bytes(32)
_login_manager = LoginManager()
_login_manager.login_view = "login"
_login_manager.init_app(_flask_app)
web_login_users: dict = {}
deAesCrypt = AesBase64("1234123412ABCDEF", "ABCDEF1234123412")


class User(UserMixin):
    """Web Login User"""

    def __init__(self):
        self.sid = "root"

    @property
    def id(self):
        """ID"""
        return self.sid


@_login_manager.user_loader
def load_user(_):
    """
    Load a user object from the user ID.

    Returns:
        User: The user object.
    """
    return User()


def get_flask_app() -> Flask:
    """get flask app instance"""
    return _flask_app


def _is_loopback(host: Optional[str]) -> bool:
    """Whether the host is only reachable from this machine"""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def _get_bind_host(app: Application) -> str:
    """Host to listen on: without a login password, only this machine"""
    # Set in docker-compose.yaml: inside a container 127.0.0.1 is out of reach, and
    # the port is published to this machine only
    if os.environ.get("TMD_WEB_HOST"):
        return os.environ["TMD_WEB_HOST"]
    if app.web_login_secret or _is_loopback(app.web_host):
        return app.web_host
    logger.warning(
        "web_login_secret is not set, so the web page only listens on 127.0.0.1 "
        "instead of web_host {!r}. Set a password to allow other machines.",
        app.web_host,
    )
    return "127.0.0.1"


def run_web_server(app: Application, host: str):
    """
    Runs a web server using the Flask framework.
    """

    get_flask_app().run(host, app.web_port, debug=app.debug_web, use_reloader=False)


def get_web_url(app: Application) -> str:
    """Address of the web page for a browser on this machine"""
    host = _get_bind_host(app)
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{app.web_port}/"


def open_browser(app: Application, timeout: float = 30):
    """Open the web page once the server answers"""
    if not app.open_browser or os.environ.get("TMD_OPEN_BROWSER") == "0":
        return
    if os.name == "posix" and sys.platform != "darwin":
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return
    url = get_web_url(app)
    address = (urlsplit(url).hostname, app.web_port)

    def wait_and_open():
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                socket.create_connection(address, timeout=1).close()
            except OSError:
                time.sleep(0.2)
                continue
            webbrowser.open(url)
            return
        logger.warning(f"The web page did not come up, try {url}")

    threading.Thread(target=wait_and_open, daemon=True).start()


# pylint: disable = W0603
def init_web(app: Application):
    """
    Set the value of the users variable.

    Args:
        users: The list of users to set.

    Returns:
        None.
    """
    global web_login_users, _web_app
    _web_app = app
    if app.web_login_secret:
        web_login_users = {"root": app.web_login_secret}
    else:
        _flask_app.config["LOGIN_DISABLED"] = True
    host = _get_bind_host(app)
    if app.debug_web:
        threading.Thread(target=run_web_server, args=(app, host)).start()
    else:
        threading.Thread(
            target=get_flask_app().run, daemon=True, args=(host, app.web_port)
        ).start()


@_flask_app.route("/login", methods=["GET", "POST"])
def login():
    """
    Function to handle the login route.

    Parameters:
    - No parameters

    Returns:
    - If the request method is "POST" and the username and
      password match the ones in the web_login_users dictionary,
      it returns a JSON response with a code of "1".
    - Otherwise, it returns a JSON response with a code of "0".
    - If the request method is not "POST", it returns the rendered "login.html" template.
    """
    if request.method == "POST":
        username = "root"
        web_login_form = {}
        for key, value in request.form.items():
            if value:
                value = deAesCrypt.decrypt(value)
            web_login_form[key] = value

        if not web_login_form.get("password"):
            return jsonify({"code": "0"})

        password = web_login_form["password"]
        if username in web_login_users and web_login_users[username] == password:
            user = User()
            login_user(user)
            return jsonify({"code": "1"})

        return jsonify({"code": "0"})

    return render_template("login.html")


@_flask_app.route("/")
@login_required
def index():
    """Index html"""
    return render_template(
        "index.html",
        download_state=(
            "pause" if get_download_state() is DownloadState.Downloading else "continue"
        ),
    )


@_flask_app.route("/get_download_status")
@login_required
def get_download_speed():
    """Get download speed"""
    return (
        '{ "download_speed" : "'
        + format_byte(get_total_download_speed())
        + '/s" , "upload_speed" : "0.00 B/s" } '
    )


@_flask_app.route("/set_download_state", methods=["POST"])
@login_required
def web_set_download_state():
    """Set download state"""
    state = request.args.get("state")

    if state == "continue" and get_download_state() is DownloadState.StopDownload:
        set_download_state(DownloadState.Downloading)
        return "pause"

    if state == "pause" and get_download_state() is DownloadState.Downloading:
        set_download_state(DownloadState.StopDownload)
        return "continue"

    return state


@_flask_app.route("/get_app_version")
def get_app_version():
    """Get telegram_media_downloader version"""
    return utils.__version__


@_flask_app.route("/get_download_list")
@login_required
def get_download_list():
    """get download list"""
    if request.args.get("already_down") is None:
        return "[]"

    already_down = request.args.get("already_down") == "true"

    download_result = get_download_result()
    result = "["
    for chat_id, messages in download_result.items():
        for idx, value in messages.items():
            is_already_down = value["down_byte"] == value["total_size"]

            if already_down and not is_already_down:
                continue

            if result != "[":
                result += ","
            download_speed = format_byte(value["download_speed"]) + "/s"
            result += (
                '{ "chat":"'
                + f"{chat_id}"
                + '", "id":"'
                + f"{idx}"
                + '", "filename":"'
                + os.path.basename(value["file_name"])
                + '", "total_size":"'
                + f'{format_byte(value["total_size"])}'
                + '" ,"download_progress":"'
            )
            result += (
                f'{round(value["down_byte"] / value["total_size"] * 100, 1)}'
                + '" ,"download_speed":"'
                + download_speed
                + '" ,"save_path":"'
                + value["file_name"].replace("\\", "/")
                + '"}'
            )

    result += "]"
    return result


@_flask_app.route("/get_retry_list")
@login_required
def get_retry_list():
    """Get retry sessions: channels with pending/completed retry file counts."""
    if _web_app is None:
        return jsonify({"sessions": []})
    filter_chat_id = request.args.get("chat_id")
    sessions = []
    seen_chat_ids = set()
    retry_sessions = getattr(_web_app, "retry_sessions", {}) or {}
    for chat_id, session in retry_sessions.items():
        if filter_chat_id is not None and str(chat_id) != str(filter_chat_id):
            continue
        seen_chat_ids.add(chat_id)
        chat_config = _web_app.chat_download_config.get(chat_id)
        pending_ids = (
            list(chat_config.ids_to_retry)
            if chat_config and getattr(chat_config, "ids_to_retry", None)
            else []
        )
        message_ids = session.get("message_ids") or []
        total = len(message_ids)
        completed_count = total - len(pending_ids)
        sessions.append(
            {
                "chat_id": chat_id,
                "chat_title": session.get("chat_title") or str(chat_id),
                "pending_ids": pending_ids,
                "total": total,
                "completed_count": completed_count,
            }
        )
    for chat_id, chat_config in getattr(_web_app, "chat_download_config", {}).items():
        if chat_id in seen_chat_ids:
            continue
        ids_to_retry = getattr(chat_config, "ids_to_retry", None) or []
        if not ids_to_retry:
            continue
        if filter_chat_id is not None and str(chat_id) != str(filter_chat_id):
            continue
        sessions.append(
            {
                "chat_id": chat_id,
                "chat_title": str(chat_id),
                "pending_ids": list(ids_to_retry),
                "total": len(ids_to_retry),
                "completed_count": 0,
            }
        )
    return jsonify({"sessions": sessions})


# ---------------------------------------------------------------------------
# Channel cleanup / dedup dashboard
#
# The Flask server runs in a daemon thread while the pyrogram user client runs
# on ``_web_app.loop``. Any coroutine that touches the client (leave/archive/
# mute) is bridged onto that loop via ``_run_on_loop``. Heavy synchronous work
# (dedup hashing/overlap) runs in its own ``threading.Thread`` so it never
# blocks the request thread or the asyncio loop.
# ---------------------------------------------------------------------------

# Module-global status for the background rebuild worker.
_cleanup_status: dict = {
    "running": False,
    "last_run": "",
    "last_error": None,
    "hashed_remaining": 0,
    "stage": "",
    "phase": "",  # "hashing" | "overlap" | "audit"
    "hashed_done": 0,  # live counter during the hashing phase
    "hashed_total": 0,  # denominator for the hashing phase
    "started_at": "",  # ISO timestamp the current/last rebuild began
}


def _client_loop():
    """Return the loop the pyrogram client is actually bound to.

    Prefers ``_client_loop`` (captured from inside the client's own running
    context in ``start_server``) over the ``app.loop`` attribute, so the web
    thread always schedules onto the exact loop that owns the client's session
    primitives. Mismatching these is what produces
    "got Future attached to a different loop".
    """
    if _web_app is None:
        return None
    return getattr(_web_app, "_client_loop", None) or getattr(_web_app, "loop", None)


def _run_on_loop(make_coro, timeout=60):
    """Schedule a coroutine on the client's asyncio loop and wait for it.

    The web server lives in a separate thread from the pyrogram client. Accepts
    either a coroutine or, preferably, a zero-arg callable that *returns* a
    coroutine. The callable form is constructed inside the target loop, so the
    pyrogram coroutine is both created and awaited on the same loop the client's
    session lives on -- the robust way to avoid "attached to a different loop".
    Raises ``RuntimeError`` if the loop is unavailable.
    """
    loop = _client_loop()
    if loop is None:
        raise RuntimeError("event loop unavailable")
    if loop.is_closed():
        raise RuntimeError("event loop is closed")

    if callable(make_coro):

        async def _runner():
            return await make_coro()

        coro = _runner()
    else:
        coro = make_coro

    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return fut.result(timeout=timeout)


def _get_cleanup_db():
    """Return the search database, or None if search is disabled."""
    if _web_app is None:
        return None
    return getattr(_web_app, "_search_db", None)


def _get_cleanup_client():
    """Return the pyrogram user client, or None if unavailable."""
    if _web_app is None:
        return None
    return getattr(_web_app, "_user_client", None)


def _get_dedup_cfg() -> dict:
    """Return the ``dedup:`` config section (always a dict)."""
    if _web_app is None:
        return {}
    return (_web_app.config or {}).get("dedup", {}) or {}


def _overlap_pair_count(db) -> int:
    """Count rows in the channel_overlap table (best-effort)."""
    try:
        cursor = db.conn.execute("SELECT COUNT(*) FROM channel_overlap")
        return cursor.fetchone()[0]
    except Exception:  # noqa: BLE001 - missing table / closed conn -> 0
        return 0


def _coerce_chat_id(cid):
    """Coerce a chat id: numeric -> int, usernames/strings pass through as-is."""
    if isinstance(cid, bool):
        return cid
    if isinstance(cid, int):
        return cid
    if isinstance(cid, str):
        stripped = cid.strip()
        try:
            return int(stripped)
        except (ValueError, TypeError):
            return stripped
    return cid


def _parse_iso_date(value: str):
    """Parse an ISO-ish date string into an aware datetime, or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


@_flask_app.route("/cleanup")
@login_required
def cleanup_page():
    """Render the channel cleanup dashboard."""
    return render_template("cleanup.html")


@_flask_app.route("/api/cleanup/status")
@login_required
def cleanup_status():
    """Report dedup index health and the rebuild worker state."""
    try:
        db = _get_cleanup_db()
        if db is None:
            return jsonify({"error": "search index not enabled"}), 503

        hashed_remaining = 0
        channels = 0
        # During the hashing phase, derive "remaining" from the live counters so
        # we don't run a full NOT-EXISTS scan every poll while the worker is busy.
        if (
            _cleanup_status.get("running")
            and _cleanup_status.get("phase") == "hashing"
            and _cleanup_status.get("hashed_total")
        ):
            hashed_remaining = max(
                0,
                _cleanup_status["hashed_total"] - _cleanup_status.get("hashed_done", 0),
            )
        else:
            try:
                hashed_remaining = db.count_unhashed()
            except Exception:  # noqa: BLE001
                hashed_remaining = 0
        try:
            channels = len(db.get_channel_meta())
        except Exception:  # noqa: BLE001
            channels = 0

        return jsonify(
            {
                "running": _cleanup_status["running"],
                "last_run": _cleanup_status["last_run"],
                "last_error": _cleanup_status["last_error"],
                "hashed_remaining": hashed_remaining,
                "channels": channels,
                "overlap_pairs": _overlap_pair_count(db),
                "stage": _cleanup_status["stage"],
                "phase": _cleanup_status.get("phase", ""),
                "hashed_done": _cleanup_status.get("hashed_done", 0),
                "hashed_total": _cleanup_status.get("hashed_total", 0),
                "started_at": _cleanup_status.get("started_at", ""),
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@_flask_app.route("/api/cleanup/search")
@login_required
def cleanup_search():
    """Fuzzy search the index for messages matching a query."""
    try:
        db = _get_cleanup_db()
        if db is None:
            return jsonify({"error": "search index not enabled"}), 503

        query = (request.args.get("q") or "").strip()
        if not query:
            return jsonify({"results": []})

        try:
            limit = int(request.args.get("limit", 40))
        except (ValueError, TypeError):
            limit = 40

        from search.fuzzy_search import fuzzy_search

        results = fuzzy_search(db, query, threshold=60, max_results=limit)
        out = [
            {
                "message_id": r.message_id,
                "channel_id": r.channel_id,
                "channel_title": r.channel_title,
                "text": r.text,
                "filename": r.filename,
                "media_type": r.media_type,
                "date": r.date,
                "score": r.score,
                "match_field": r.match_field,
                "preview": r.preview,
                "message_link": r.message_link,
            }
            for r in results
        ]
        return jsonify({"results": out})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@_flask_app.route("/api/cleanup/overlap")
@login_required
def cleanup_overlap():
    """Channel pairs sharing content, ordered by shared message count."""
    try:
        db = _get_cleanup_db()
        if db is None:
            return jsonify({"error": "search index not enabled"}), 503

        cfg = _get_dedup_cfg()
        try:
            min_shared = int(request.args.get("min_shared", cfg.get("min_shared", 5)))
        except (ValueError, TypeError):
            min_shared = int(cfg.get("min_shared", 5))
        try:
            limit = int(request.args.get("limit", 300))
        except (ValueError, TypeError):
            limit = 300

        pairs = db.get_overlap_pairs(min_shared=min_shared, limit=limit)
        return jsonify({"pairs": pairs})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@_flask_app.route("/api/cleanup/groups")
@login_required
def cleanup_groups():
    """Redundant channels grouped under a 'keeper' (containment tree)."""
    try:
        db = _get_cleanup_db()
        if db is None:
            return jsonify({"error": "search index not enabled"}), 503

        cfg = _get_dedup_cfg()
        try:
            min_overlap = float(
                request.args.get("min_overlap", cfg.get("subset_overlap", 0.8))
            )
        except (ValueError, TypeError):
            min_overlap = float(cfg.get("subset_overlap", 0.8))
        try:
            min_shared = int(request.args.get("min_shared", cfg.get("min_shared", 5)))
        except (ValueError, TypeError):
            min_shared = int(cfg.get("min_shared", 5))
        try:
            limit = int(request.args.get("limit", 200))
        except (ValueError, TypeError):
            limit = 200

        return jsonify(
            db.get_coverage_groups(
                min_overlap=min_overlap, min_shared=min_shared, limit=limit
            )
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@_flask_app.route("/api/cleanup/subsets")
@login_required
def cleanup_subsets():
    """Channels whose content is largely contained in another channel."""
    try:
        db = _get_cleanup_db()
        if db is None:
            return jsonify({"error": "search index not enabled"}), 503

        cfg = _get_dedup_cfg()
        try:
            min_overlap = float(
                request.args.get("min_overlap", cfg.get("subset_overlap", 0.8))
            )
        except (ValueError, TypeError):
            min_overlap = float(cfg.get("subset_overlap", 0.8))
        try:
            limit = int(request.args.get("limit", 300))
        except (ValueError, TypeError):
            limit = 300
        min_shared = int(cfg.get("min_shared", 5))

        subsets = db.get_subset_suggestions(
            min_overlap=min_overlap, min_shared=min_shared, limit=limit
        )
        return jsonify({"subsets": subsets})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@_flask_app.route("/api/cleanup/channels")
@login_required
def cleanup_channels():
    """All enriched per-channel metadata rows."""
    try:
        db = _get_cleanup_db()
        if db is None:
            return jsonify({"error": "search index not enabled"}), 503
        return jsonify({"channels": db.get_channel_meta()})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@_flask_app.route("/api/cleanup/inactive")
@login_required
def cleanup_inactive():
    """Channels with no posts in the last N months, oldest first.

    Channels with no recorded ``last_message_date`` are treated as inactive
    with ``days_inactive`` set to null and sorted to the very top.
    """
    try:
        db = _get_cleanup_db()
        if db is None:
            return jsonify({"error": "search index not enabled"}), 503

        cfg = _get_dedup_cfg()
        try:
            months = int(request.args.get("months", cfg.get("inactive_months", 6)))
        except (ValueError, TypeError):
            months = int(cfg.get("inactive_months", 6))

        now = datetime.now(timezone.utc)
        cutoff_days = months * 30
        result = []
        for meta in db.get_channel_meta():
            last = meta.get("last_message_date") or ""
            dt = _parse_iso_date(last)
            if dt is None:
                # No known activity -> treat as inactive, sort to top.
                item = dict(meta)
                item["days_inactive"] = None
                result.append(item)
                continue
            days = (now - dt).days
            if days >= cutoff_days:
                item = dict(meta)
                item["days_inactive"] = days
                result.append(item)

        # Oldest first: unknown (None) at the very top, then largest days first.
        result.sort(
            key=lambda m: (
                m["days_inactive"] is not None,
                -(m["days_inactive"] or 0),
            )
        )
        return jsonify({"channels": result})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@_flask_app.route("/api/cleanup/storage")
@login_required
def cleanup_storage():
    """Channels ranked by indexed message_count (storage footprint)."""
    try:
        db = _get_cleanup_db()
        if db is None:
            return jsonify({"error": "search index not enabled"}), 503
        channels = sorted(
            db.get_channel_meta(),
            key=lambda m: m.get("message_count", 0) or 0,
            reverse=True,
        )
        return jsonify({"channels": channels})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@_flask_app.route("/api/cleanup/unread")
@login_required
def cleanup_unread():
    """Channels with unread messages, most unread first."""
    try:
        db = _get_cleanup_db()
        if db is None:
            return jsonify({"error": "search index not enabled"}), 503
        channels = [
            m for m in db.get_channel_meta() if (m.get("unread_count", 0) or 0) > 0
        ]
        channels.sort(key=lambda m: m.get("unread_count", 0) or 0, reverse=True)
        return jsonify({"channels": channels})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@_flask_app.route("/api/cleanup/dead")
@login_required
def cleanup_dead():
    """Channels flagged dead or no longer joined."""
    try:
        db = _get_cleanup_db()
        if db is None:
            return jsonify({"error": "search index not enabled"}), 503
        channels = [
            m
            for m in db.get_channel_meta()
            if m.get("is_dead") or not m.get("is_member")
        ]
        return jsonify({"channels": channels})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


def _rebuild_worker(do_dedup: bool, do_audit: bool):
    """Background worker: hash/overlap (dedup) then channel audit.

    Runs entirely off the request thread. Dedup is synchronous and heavy so it
    runs here directly; the audit is async and is scheduled onto the client's
    loop via ``run_coroutine_threadsafe`` and waited on.
    """
    db = _get_cleanup_db()
    client = _get_cleanup_client()
    cfg = _get_dedup_cfg()

    def _on_progress(done, total):
        _cleanup_status["hashed_done"] = done
        _cleanup_status["hashed_total"] = total

    def _on_phase(name):
        # "hashing" -> "overlap"; keep the coarse stage label in sync too.
        _cleanup_status["phase"] = name
        _cleanup_status["stage"] = name

    try:
        if do_dedup and db is not None:
            _cleanup_status["phase"] = "hashing"
            _cleanup_status["stage"] = "hashing"
            _cleanup_status["hashed_done"] = 0
            _cleanup_status["hashed_total"] = 0
            from search import dedup

            dedup.run_dedup(db.db_path, cfg, progress=_on_progress, on_phase=_on_phase)

        if do_audit and client is not None and db is not None:
            _cleanup_status["phase"] = "audit"
            _cleanup_status["stage"] = "audit"
            loop = _client_loop()
            if loop is not None and not loop.is_closed():
                from search import channel_audit

                fut = asyncio.run_coroutine_threadsafe(
                    channel_audit.run_audit(client, db, cfg), loop
                )
                fut.result()

        _cleanup_status["last_error"] = None
    except Exception as exc:  # noqa: BLE001 - record but never crash the worker
        _cleanup_status["last_error"] = str(exc)
    finally:
        _cleanup_status["phase"] = ""
        try:
            if db is not None:
                _cleanup_status["hashed_remaining"] = db.count_unhashed()
        except Exception:  # noqa: BLE001
            pass
        _cleanup_status["stage"] = ""
        _cleanup_status["last_run"] = datetime.now(timezone.utc).isoformat()
        _cleanup_status["running"] = False


@_flask_app.route("/api/cleanup/rebuild", methods=["POST"])
@login_required
def cleanup_rebuild():
    """Kick off a background dedup + audit rebuild (single worker thread)."""
    try:
        db = _get_cleanup_db()
        if db is None:
            return jsonify({"error": "search index not enabled"}), 503

        if _cleanup_status["running"]:
            return jsonify({"started": False, "running": True})

        body = request.get_json(silent=True) or {}
        do_dedup = bool(body.get("dedup", True))
        do_audit = bool(body.get("audit", True))

        _cleanup_status["running"] = True
        _cleanup_status["stage"] = "starting"
        _cleanup_status["phase"] = "starting"
        _cleanup_status["hashed_done"] = 0
        _cleanup_status["hashed_total"] = 0
        _cleanup_status["last_error"] = None
        _cleanup_status["started_at"] = datetime.now(timezone.utc).isoformat()

        threading.Thread(
            target=_rebuild_worker,
            args=(do_dedup, do_audit),
            daemon=True,
        ).start()

        return jsonify({"started": True, "running": True})
    except Exception as exc:  # noqa: BLE001
        _cleanup_status["running"] = False
        _cleanup_status["stage"] = ""
        return jsonify({"error": str(exc)}), 500


@_flask_app.route("/api/cleanup/leave", methods=["POST"])
@login_required
def cleanup_leave():
    """Leave one or more chats on Telegram (irreversible-ish, requires confirm)."""
    try:
        client = _get_cleanup_client()
        if client is None:
            return jsonify({"error": "user client unavailable"}), 503

        body = request.get_json(silent=True) or {}
        if not body.get("confirm"):
            return jsonify({"error": "confirmation required"}), 400

        chat_ids = body.get("chat_ids") or []
        results = []
        for raw in chat_ids:
            cid = _coerce_chat_id(raw)
            try:
                _run_on_loop(lambda c=cid: client.leave_chat(c), timeout=30)
                results.append({"chat_id": raw, "ok": True, "error": None})
            except Exception as exc:  # noqa: BLE001
                results.append({"chat_id": raw, "ok": False, "error": str(exc)})
        return jsonify({"results": results})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@_flask_app.route("/api/cleanup/archive", methods=["POST"])
@login_required
def cleanup_archive():
    """Archive or unarchive chats. Tries batch API, falls back to per-chat."""
    try:
        client = _get_cleanup_client()
        if client is None:
            return jsonify({"error": "user client unavailable"}), 503

        body = request.get_json(silent=True) or {}
        archived = bool(body.get("archived"))
        raw_ids = body.get("chat_ids") or []
        ids = [_coerce_chat_id(c) for c in raw_ids]

        batch_method = "archive_chats" if archived else "unarchive_chats"
        results = []

        # Prefer the batch API (kurigram/pyrogram Client.archive_chats /
        # unarchive_chats accept a single id or an iterable of ids).
        batch = getattr(client, batch_method, None)
        if callable(batch) and ids:
            try:
                _run_on_loop(lambda: batch(ids), timeout=60)
                results = [{"chat_id": r, "ok": True, "error": None} for r in raw_ids]
                return jsonify({"results": results})
            except Exception as exc:  # noqa: BLE001
                # Fall through to per-chat best-effort below.
                batch_error = str(exc)
                logging.getLogger("web").debug(
                    "batch %s failed, falling back: %s", batch_method, batch_error
                )

        for raw in raw_ids:
            cid = _coerce_chat_id(raw)
            single = getattr(client, batch_method, None)
            if not callable(single):
                results.append({"chat_id": raw, "ok": False, "error": "unsupported"})
                continue
            try:
                _run_on_loop(lambda c=cid, fn=single: fn(c), timeout=30)
                results.append({"chat_id": raw, "ok": True, "error": None})
            except Exception as exc:  # noqa: BLE001
                results.append({"chat_id": raw, "ok": False, "error": str(exc)})
        return jsonify({"results": results})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


def _mute_chat(client, cid, muted: bool):
    """Best-effort mute/unmute via whichever client API is present.

    Returns a coroutine if a supported API is found, otherwise raises
    ``NotImplementedError`` so the caller can report ``unsupported``.

    On the installed kurigram fork this resolves to
    ``Client.update_chat_notifications(chat_id, mute=...)``. The
    ``mute_chat``/``unmute_chat``/``set_chat_notification`` branches cover
    other forks/versions where those helpers exist instead.
    """
    # kurigram fork's primary API: update_chat_notifications(chat_id, mute=bool).
    update = getattr(client, "update_chat_notifications", None)
    if callable(update):
        return update(cid, mute=muted)
    # Dedicated mute/unmute helpers on some forks.
    if muted and callable(getattr(client, "mute_chat", None)):
        return client.mute_chat(cid)
    if not muted and callable(getattr(client, "unmute_chat", None)):
        return client.unmute_chat(cid)
    # Single toggle taking a bool on yet other forks.
    toggle = getattr(client, "set_chat_notification", None)
    if callable(toggle):
        return toggle(cid, muted)
    raise NotImplementedError("mute API unavailable")


@_flask_app.route("/api/cleanup/mute", methods=["POST"])
@login_required
def cleanup_mute():
    """Mute or unmute chats. Degrades to ``unsupported`` if no client API."""
    try:
        client = _get_cleanup_client()
        if client is None:
            return jsonify({"error": "user client unavailable"}), 503

        body = request.get_json(silent=True) or {}
        muted = bool(body.get("muted"))
        raw_ids = body.get("chat_ids") or []

        results = []
        for raw in raw_ids:
            cid = _coerce_chat_id(raw)
            try:
                # _mute_chat both selects the API and builds the coroutine; defer
                # it into the loop thread so it runs on the client's own loop.
                _run_on_loop(lambda c=cid: _mute_chat(client, c, muted), timeout=30)
                results.append({"chat_id": raw, "ok": True, "error": None})
            except NotImplementedError:
                results.append({"chat_id": raw, "ok": False, "error": "unsupported"})
            except Exception as exc:  # noqa: BLE001
                results.append({"chat_id": raw, "ok": False, "error": str(exc)})
        return jsonify({"results": results})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@_flask_app.route("/api/cleanup/prune", methods=["POST"])
@login_required
def cleanup_prune():
    """Drop channels from the LOCAL index only (no Telegram side effects)."""
    try:
        db = _get_cleanup_db()
        if db is None:
            return jsonify({"error": "search index not enabled"}), 503

        body = request.get_json(silent=True) or {}
        chat_ids = body.get("chat_ids") or []
        results = []
        for raw in chat_ids:
            try:
                deleted = db.delete_channel(int(raw))
                results.append({"chat_id": raw, "ok": True, "deleted": deleted})
            except Exception as exc:  # noqa: BLE001
                results.append(
                    {"chat_id": raw, "ok": False, "deleted": 0, "error": str(exc)}
                )
        return jsonify({"results": results})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500


@_flask_app.route("/api/cleanup/leave_prune", methods=["POST"])
@login_required
def cleanup_leave_prune():
    """Leave a chat on Telegram AND prune it from the local index.

    Designed for dead/expired channels: it attempts to leave first, then prunes
    the local index **regardless of whether the leave succeeded** (a dead channel
    you have already been removed from will fail to leave, but you still want it
    gone from the index). Each result reports both outcomes.
    """
    try:
        db = _get_cleanup_db()
        if db is None:
            return jsonify({"error": "search index not enabled"}), 503

        body = request.get_json(silent=True) or {}
        if not body.get("confirm"):
            return jsonify({"error": "confirmation required"}), 400

        client = _get_cleanup_client()
        chat_ids = body.get("chat_ids") or []
        results = []
        for raw in chat_ids:
            cid = _coerce_chat_id(raw)
            left = False
            leave_error = None

            # 1) Best-effort leave on Telegram.
            if client is None:
                leave_error = "user client unavailable"
            else:
                try:
                    _run_on_loop(lambda c=cid: client.leave_chat(c), timeout=30)
                    left = True
                except Exception as exc:  # noqa: BLE001
                    leave_error = str(exc)

            # 2) Prune the local index no matter what (the whole point here).
            try:
                deleted = db.delete_channel(int(cid))
            except (ValueError, TypeError):
                results.append(
                    {
                        "chat_id": raw,
                        "ok": False,
                        "left": left,
                        "error": "prune failed: non-numeric channel id",
                    }
                )
                continue
            except Exception as exc:  # noqa: BLE001
                results.append(
                    {
                        "chat_id": raw,
                        "ok": False,
                        "left": left,
                        "error": "prune failed: %s" % exc,
                    }
                )
                continue

            if left:
                note = "left + pruned"
            elif leave_error:
                note = "pruned (leave failed: %s)" % leave_error
            else:
                note = "pruned"
            results.append(
                {
                    "chat_id": raw,
                    "ok": True,
                    "left": left,
                    "deleted": deleted,
                    "note": note,
                    "error": None,
                }
            )
        return jsonify({"results": results})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500
