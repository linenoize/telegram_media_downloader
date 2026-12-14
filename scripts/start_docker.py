#!/usr/bin/env python3
"""Start the app in Docker and open its web page.

    python scripts/start_docker.py          # or double-click start_docker.bat

Builds the image if the code changed, copies an existing search index into Docker the
first time, starts the container and follows its log. Ctrl+C stops following the log;
the app keeps running. Stop it with: docker compose down
"""

import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVICE = "telegram_media_downloader"
STARTUP_TIMEOUT = 120

# Runs in the container: copy to a temporary name first, so an interrupted copy is
# not mistaken for the index
_IMPORT_INDEX = """
import os, shutil
target = os.environ["TMD_SEARCH_DB"]
if not os.path.exists(target):
    print("Copying the search index into Docker (first start only)...", flush=True)
    shutil.copyfile("/import.db", target + ".part")
    os.replace(target + ".part", target)
"""


def compose(*args, **kwargs):
    """Run docker compose in the project folder"""
    return subprocess.run(
        ["docker", "compose", *args], cwd=PROJECT_ROOT, check=True, **kwargs
    )


def page_url():
    """Address of the web page, as published by docker compose"""
    port = compose("port", SERVICE, "8030", capture_output=True, text=True).stdout
    return f"http://127.0.0.1:{port.strip().rsplit(':', 1)[-1]}/"


def wait_for_page(url):
    """Docker accepts connections before the app is up, so ask for the page itself"""
    deadline = time.monotonic() + STARTUP_TIMEOUT
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(url, timeout=2).close()
            return True
        except urllib.error.HTTPError:
            return True
        except OSError:
            time.sleep(0.5)
    return False


def import_search_index():
    """Give the container the index built by runs outside Docker"""
    index = os.path.join(PROJECT_ROOT, "search_index.db")
    if not os.path.exists(index):
        return
    if os.path.exists(f"{index}-wal") and os.path.getsize(f"{index}-wal"):
        sys.exit("The app seems to be running outside Docker. Stop it first.")
    compose(
        "run", "--rm", "--no-deps", "-v", f"{index}:/import.db:ro",
        SERVICE, "python", "-c", _IMPORT_INDEX,
    )  # fmt: skip


def main():
    """Build, start and open"""
    try:
        compose("build")
        import_search_index()
        compose("up", "-d")
        url = page_url()
        if wait_for_page(url):
            print(f"Opening {url}")
            webbrowser.open(url)
        else:
            print(f"The page did not come up; check the log below, then try {url}")
        compose("logs", "-f", "--tail", "50", SERVICE)
    except subprocess.CalledProcessError as e:
        return e.returncode
    except KeyboardInterrupt:
        print("\nThe app keeps running. Stop it with: docker compose down")
    return 0


if __name__ == "__main__":
    sys.exit(main())
