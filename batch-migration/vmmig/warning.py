"""Mandatory disclaimer shown by every entry point (CLI, web UI, generated rollback scripts)."""
from __future__ import annotations

import os
import sys

WARNING_TITLE = "WARNING - NOT VALIDATED FOR PRODUCTION"
WARNING_TEXT = (
    "These scripts and this web interface are provided AS-IS, only to HELP the migration team. "
    "They have NOT been validated for production use and are NOT a Microsoft supported product. "
    "They MUST be reviewed, tested on non-production VMs and validated by the customer / "
    "integrator before being run against production. You remain responsible for backups, change "
    "management and for every action executed in your Azure environment."
)
CONFIRM_PHRASE = "I UNDERSTAND"

RED = "\033[1;97;41m"
BOLD_RED = "\033[1;31m"
RESET = "\033[0m"


def _enable_ansi():
    if os.name == "nt":
        os.system("")  # enables VT100 escape sequences on Windows 10+ consoles


def banner(stream=sys.stdout):
    _enable_ansi()
    line = "!" * 100
    print(f"{RED}{line}{RESET}", file=stream)
    print(f"{RED}!!  {WARNING_TITLE:<94}!!{RESET}", file=stream)
    print(f"{RED}{line}{RESET}", file=stream)
    words, cur = WARNING_TEXT.split(), ""
    for w in words:
        if len(cur) + len(w) + 1 > 92:
            print(f"{BOLD_RED}!!  {cur:<94}!!{RESET}", file=stream)
            cur = w
        else:
            cur = (cur + " " + w).strip()
    if cur:
        print(f"{BOLD_RED}!!  {cur:<94}!!{RESET}", file=stream)
    print(f"{RED}{line}{RESET}", file=stream)


def confirm_understanding(input_fn=input) -> bool:
    """Show the banner and require the exact phrase. Returns False (and the caller exits) otherwise."""
    banner()
    try:
        ans = input_fn(f"\nType '{CONFIRM_PHRASE}' to confirm you have read and understood this warning: ")
    except EOFError:
        ans = ""
    ok = ans.strip().upper() == CONFIRM_PHRASE
    if not ok:
        print(f"{BOLD_RED}Not confirmed - nothing was done.{RESET}")
    return ok


HTML_BANNER = (
    '<div class="vmmig-warning" role="alert"><strong>&#9888; ' + WARNING_TITLE + "</strong><br><strong>"
    + WARNING_TEXT + "</strong></div>"
)
