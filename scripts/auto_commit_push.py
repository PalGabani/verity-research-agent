"""Interval-based auto-commit and push helper for the Verity repository.

Stage every change, commit it with a generic checkpoint message, and push to
the configured remote at a fixed interval.

Environment variables:
  INTERVAL_MINUTES  Minutes between commit attempts (default: 30).
  COMMIT_MESSAGE    Base commit message (default: "chore: auto-save workspace checkpoint").
  BRANCH            Branch to commit/push (default: current branch).
  REMOTE            Git remote name (default: origin).
  DRY_RUN           Set to "1" to log actions without running git commands.
  ONCE              Set to "1" to perform a single iteration and exit.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime, timezone


def run(command: list[str], dry_run: bool = False) -> str:
    if dry_run:
        print(f"[dry-run] would run: {' '.join(command)}")
        return ""
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.stdout:
        print(result.stdout, end="")
    if result.returncode != 0 and result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    return result.stdout


def has_staged_changes(dry_run: bool = False) -> bool:
    if dry_run:
        return True
    result = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        capture_output=True,
        text=True,
        check=False,
    )
    # exit code 1 means there are staged differences; 0 means clean.
    return result.returncode != 0


def commit_and_push(interval_minutes: int, dry_run: bool = False, once: bool = False) -> None:
    branch = os.environ.get("BRANCH") or run(["git", "rev-parse", "--abbrev-ref", "HEAD"], dry_run).strip() or "main"
    remote = os.environ.get("REMOTE", "origin")
    base_message = os.environ.get("COMMIT_MESSAGE", "chore: auto-save workspace checkpoint")

    print(f"Auto-commit+push started -> remote={remote}, branch={branch}, interval={interval_minutes}m")

    while True:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        message = f"{base_message} [{now}]"

        run(["git", "add", "-A"], dry_run)

        if has_staged_changes(dry_run):
            run(["git", "commit", "-m", message], dry_run)
            run(["git", "push", remote, branch], dry_run)
            print(f"Committed and pushed: {message}")
        else:
            print(f"No changes to commit at {now}.")

        if once:
            break

        print(f"Sleeping {interval_minutes} minutes...")
        try:
            # Sleep in small chunks so Ctrl+C is responsive.
            for _ in range(interval_minutes * 60):
                time.sleep(1)
        except KeyboardInterrupt:
            print("\nInterrupted by user. Exiting.")
            return


def main() -> None:
    interval_minutes = int(os.environ.get("INTERVAL_MINUTES", "30"))
    dry_run = os.environ.get("DRY_RUN", "0") == "1"
    once = os.environ.get("ONCE", "0") == "1"
    commit_and_push(interval_minutes, dry_run=dry_run, once=once)


if __name__ == "__main__":
    main()
