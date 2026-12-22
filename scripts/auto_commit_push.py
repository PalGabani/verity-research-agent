"""Interval-based auto-commit and push helper for the Verity repository.

Stages every change, commits it with a generic checkpoint message, and pushes
to the configured remote at a fixed interval. A commit is created on every
interval where changes exist — changes are never held back for a single
batch commit at the end.

Environment variables (all have CLI equivalents):
  INTERVAL_MINUTES  Minutes between commit attempts (default: 30).
  COMMIT_MESSAGE    Base commit message (default:
                    "chore: auto-save workspace checkpoint").
  BRANCH            Branch to commit/push (default: current branch).
  REMOTE            Git remote name (default: origin).
  DRY_RUN           Set to "1" to log actions without running git commands.
  ONCE              Set to "1" to perform a single iteration and exit.
  MAX_ITERATIONS    Stop after this many commit attempts (default: unlimited).
  LOG_FILE          Optional file to append log lines to.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime, timezone


def log(message: str, log_file: str | None = None) -> None:
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    line = f"[{timestamp}] {message}"
    print(line)
    if log_file:
        with open(log_file, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def run(
    command: list[str],
    dry_run: bool = False,
    quiet: bool = False,
) -> subprocess.CompletedProcess:
    if dry_run:
        log(f"[dry-run] would run: {' '.join(command)}")
        return subprocess.CompletedProcess(command, 0, "", "")
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
    )
    if not quiet and result.stdout:
        print(result.stdout, end="")
    if result.returncode != 0 and result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    return result


def git(config_key: str, dry_run: bool = False) -> str:
    if dry_run:
        return ""
    result = run(["git", "config", "--get", config_key], dry_run)
    return result.stdout.strip()


def has_git_identity(dry_run: bool = False) -> bool:
    name = git("user.name", dry_run)
    email = git("user.email", dry_run)
    return bool(name and email)


def has_staged_changes(dry_run: bool = False) -> bool:
    if dry_run:
        return True
    result = run(["git", "diff", "--cached", "--quiet"], dry_run)
    # exit code 1 means there are staged differences; 0 means clean.
    return result.returncode != 0


def staged_files(dry_run: bool = False) -> list[str]:
    if dry_run:
        return []
    result = run(
        ["git", "diff", "--cached", "--name-status", "-r"], dry_run
    )
    files: list[str] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        files.append(parts[-1] if parts else line)
    return files


def current_branch(dry_run: bool = False) -> str:
    if dry_run:
        return "main"
    result = run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], dry_run, quiet=True
    )
    return result.stdout.strip() or "main"


def commit_changes(message: str, body: str, dry_run: bool = False) -> bool:
    command = ["git", "commit", "-m", message]
    if body:
        command.extend(["-m", body])
    result = run(command, dry_run)
    if result.returncode != 0:
        log(f"Commit failed (exit {result.returncode}); nothing may have changed.")
        return False
    log(f"Committed: {message}")
    return True


def push_changes(remote: str, branch: str, dry_run: bool = False) -> bool:
    result = run(["git", "push", remote, branch], dry_run)
    if result.returncode != 0:
        log(f"Push to {remote}/{branch} failed (exit {result.returncode}); will retry next interval.")
        return False
    log(f"Pushed to {remote}/{branch}.")
    return True


def build_commit_body(changed_files: list[str]) -> str:
    if not changed_files:
        return ""
    lines = ["Auto-committed changed files:", ""]
    lines.extend(f"- {path}" for path in changed_files[:50])
    if len(changed_files) > 50:
        lines.append(f"- ... and {len(changed_files) - 50} more")
    return "\n".join(lines)


def commit_and_push(
    interval_minutes: int,
    dry_run: bool = False,
    once: bool = False,
    max_iterations: int | None = None,
    log_file: str | None = None,
) -> None:
    branch = os.environ.get("BRANCH") or current_branch(dry_run)
    remote = os.environ.get("REMOTE", "origin")
    base_message = os.environ.get(
        "COMMIT_MESSAGE", "chore: auto-save workspace checkpoint"
    )

    if not dry_run and not has_git_identity(dry_run):
        log(
            "ERROR: no git user.name/user.email configured. "
            "Set them (e.g. `git config user.name \"Verity Auto-commit\"` and "
            "`git config user.email \"verity-auto-commit@users.noreply.github.com\"`) "
            "before running.",
            log_file,
        )
        return

    log(
        f"Auto-commit+push started -> remote={remote}, branch={branch}, "
        f"interval={interval_minutes}m, dry_run={dry_run}, once={once}",
        log_file,
    )

    iteration = 0
    while True:
        iteration += 1
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        message = f"{base_message} [{now}]"

        run(["git", "add", "-A"], dry_run)

        if not has_staged_changes(dry_run):
            log(f"No changes to commit at {now}.", log_file)
        else:
            changed = staged_files(dry_run)
            body = build_commit_body(changed)
            if commit_changes(message, body, dry_run):
                push_changes(remote, branch, dry_run)

        if once:
            break
        if max_iterations is not None and iteration >= max_iterations:
            log(f"Reached max iterations ({max_iterations}). Exiting.", log_file)
            break

        log(f"Sleeping {interval_minutes} minutes...", log_file)
        try:
            # Sleep in small chunks so Ctrl+C stays responsive.
            for _ in range(interval_minutes * 60):
                time.sleep(1)
        except KeyboardInterrupt:
            log("\nInterrupted by user. Exiting.", log_file)
            return


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Interval-based auto-commit and push helper for Verity."
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.environ.get("INTERVAL_MINUTES", "30")),
        help="Minutes between commit attempts (default: 30).",
    )
    parser.add_argument(
        "--message",
        default=os.environ.get(
            "COMMIT_MESSAGE", "chore: auto-save workspace checkpoint"
        ),
        help="Base commit message (default: chore: auto-save workspace checkpoint).",
    )
    parser.add_argument("--branch", default=os.environ.get("BRANCH"), help="Branch to commit/push (default: current branch).")
    parser.add_argument(
        "--remote",
        default=os.environ.get("REMOTE", "origin"),
        help="Git remote name (default: origin).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log actions without running git commands.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Perform a single iteration and exit.",
    )
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=None,
        help="Stop after this many commit attempts (default: unlimited).",
    )
    parser.add_argument(
        "--log-file",
        default=os.environ.get("LOG_FILE"),
        help="Optional file to append log lines to.",
    )
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if args.branch:
        os.environ["BRANCH"] = args.branch
    if args.message:
        os.environ["COMMIT_MESSAGE"] = args.message
    if args.remote:
        os.environ["REMOTE"] = args.remote

    commit_and_push(
        interval_minutes=args.interval,
        dry_run=args.dry_run,
        once=args.once,
        max_iterations=args.max_iterations,
        log_file=args.log_file,
    )


if __name__ == "__main__":
    main()
