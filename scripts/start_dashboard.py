#!/usr/bin/env python3
"""Single-command launcher: start the media downloader and open the dashboard.

Starts ``media_downloader.py`` as a subprocess (inheriting the console so any
first-run Telegram login prompt still works), waits for the web server to come
up, then opens the Channel Cleanup dashboard in the default browser.

Run it from anywhere -- it cd's to the project root itself:

    python scripts/start_dashboard.py          # or double-click start_dashboard.bat

Stop everything with Ctrl+C in this console.
"""

import os
import socket
import subprocess
import sys
import time
import webbrowser

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
PAGE = "/cleanup"            # open the cleanup dashboard; use "/" for the main UI
STARTUP_TIMEOUT = 120        # seconds to wait for the web server before giving up


def read_web_config():
    """Best-effort read of web_host / web_port from config.yaml."""
    host, port = "127.0.0.1", 8030
    cfg = os.path.join(PROJECT_ROOT, "config.yaml")
    data = None
    try:
        from ruamel.yaml import YAML

        with open(cfg, encoding="utf-8") as fh:
            data = YAML(typ="safe").load(fh)
    except Exception:
        try:
            import yaml  # type: ignore

            with open(cfg, encoding="utf-8") as fh:
                data = yaml.safe_load(fh)
        except Exception:
            data = None
    if isinstance(data, dict):
        if data.get("web_host"):
            host = str(data["web_host"])
        try:
            port = int(data.get("web_port") or port)
        except (TypeError, ValueError):
            pass
    return host, port


def app_python():
    """Prefer the project's venv interpreter, else whatever runs this script."""
    if os.name == "nt":
        venv = os.path.join(PROJECT_ROOT, "venv", "Scripts", "python.exe")
    else:
        venv = os.path.join(PROJECT_ROOT, "venv", "bin", "python")
    return venv if os.path.exists(venv) else sys.executable


def wait_for_port(proc, host, port, timeout):
    """Return True once the port accepts a connection, False on timeout/exit."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False  # the app exited before the server came up
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1)
            try:
                sock.connect((host, port))
                return True
            except OSError:
                time.sleep(0.5)
    return False


def main():
    os.chdir(PROJECT_ROOT)
    host, port = read_web_config()
    # 0.0.0.0 means "all interfaces" to the server; the browser needs a real host.
    browser_host = "127.0.0.1" if host in ("0.0.0.0", "", "::") else host
    url = f"http://{browser_host}:{port}{PAGE}"

    py = app_python()
    print(f"Starting media downloader using {py}")
    print("(complete any Telegram login prompt here in this console)")
    proc = subprocess.Popen([py, "media_downloader.py"], cwd=PROJECT_ROOT)

    try:
        print(f"Waiting for the web server on {browser_host}:{port} ...")
        if wait_for_port(proc, browser_host, port, STARTUP_TIMEOUT):
            print(f"Opening {url}")
            webbrowser.open(url)
        elif proc.poll() is not None:
            print("media_downloader exited before the web server started "
                  "(check the log above).")
        else:
            print(f"Web server not reachable after {STARTUP_TIMEOUT}s; "
                  f"open {url} manually once it's up.")
        proc.wait()
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
    return proc.returncode or 0


if __name__ == "__main__":
    sys.exit(main())
