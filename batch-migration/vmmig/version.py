"""Build identification (GitHub commit hash + commit date) shown in the web UI header.

Resolution order:
1. a git clone: ``git log -1`` (plus a "local changes" flag when the working tree is modified);
2. a GitHub "Download ZIP" / ``git archive``: ``_version.txt`` is filled by the ``export-subst``
   attribute (see the repository ``.gitattributes``);
3. otherwise the build is reported as unknown.
"""
from __future__ import annotations

import subprocess
from functools import lru_cache
from pathlib import Path

REPO_URL = "https://github.com/jbandeira/VMReplacement"
VERSION_FILE = Path(__file__).with_name("_version.txt")


def parse(text: str) -> tuple[str, str] | None:
    """'<full hash>|<ISO commit date>' -> (hash, date); None while the placeholder is not substituted."""
    text = (text or "").strip()
    if not text or "$Format" in text or "|" not in text:
        return None
    commit, date = (p.strip() for p in text.split("|", 1))
    return (commit, date) if len(commit) >= 7 else None


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(VERSION_FILE.parent), *args], capture_output=True, text=True,
                          timeout=5, check=True).stdout.strip()


def _from_git() -> dict | None:
    try:
        found = parse(_git("log", "-1", "--format=%H|%cI"))
        dirty = bool(_git("status", "--porcelain", "--untracked-files=no", "--", ".."))
    except (OSError, subprocess.SubprocessError):
        return None
    return dict(_info(*found), source="git", dirty=dirty) if found else None


def _from_file() -> dict | None:
    try:
        found = parse(VERSION_FILE.read_text(encoding="utf-8"))
    except OSError:
        return None
    return dict(_info(*found), source="archive", dirty=False) if found else None


def _info(commit: str, date: str) -> dict:
    return {"commit": commit, "short": commit[:7], "date": date[:16].replace("T", " "), "date_iso": date,
            "url": f"{REPO_URL}/commit/{commit}"}


@lru_cache(maxsize=1)
def get() -> dict:
    return _from_git() or _from_file() or {"commit": None, "short": "unknown", "date": "", "date_iso": "",
                                             "url": REPO_URL, "source": "unknown", "dirty": False}
