#!/usr/bin/env python3
"""
entrypoint_picker.py - locate the real Telegram bot entry file.

Scans top-level *.py for bot-construction signals, ranks them, and can move
the losers into legacy/ and point the Dockerfile CMD at the winner.

Dry run by default. Nothing is moved without --apply.

    python entrypoint_picker.py                 # report only
    python entrypoint_picker.py --apply         # move losers, rename winner
    python entrypoint_picker.py --apply --yes   # no confirmation prompt
"""

import argparse
import re
import shutil
import sys
from pathlib import Path

SELF = Path(__file__).name

# Files that live next to the bot but are never the bot.
KNOWN_HELPERS = {
    "check_telegram_token.py",
    "inspect_httpx.py",
    "setup.py",
    "conftest.py",
    "entrypoint_picker.py",
}

# (regex, weight, label)
SIGNALS = [
    (re.compile(r"\bApplicationBuilder\b"), 40, "ApplicationBuilder"),
    (re.compile(r"\.run_polling\s*\("), 40, "run_polling"),
    (re.compile(r"^\s*(from|import)\s+automation\b", re.M), 15, "imports automation"),
    (re.compile(r"__name__\s*==\s*[\"']__main__[\"']"), 10, "main guard"),
    (re.compile(r"\bpost_(init|shutdown)\b"), 5, "lifecycle hooks"),
    (re.compile(r"\bCommandHandler\b"), 5, "CommandHandler"),
    (re.compile(r"\bTELEGRAM_TOKEN\b|\bBOT_TOKEN\b"), 5, "token env"),
    (re.compile(r"\bCallbackQueryHandler\b"), 3, "callback queries"),
    (re.compile(r"\bselenium\b|\bundetected_chromedriver\b"), 5, "selenium"),
]

MIN_WINNER = 50
MIN_MARGIN = 15


def scan(root: Path):
    rows = []
    for path in sorted(root.glob("*.py")):
        if path.name == SELF:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"  ! unreadable: {path.name} ({exc})")
            continue

        score = 0
        hits = []
        for pattern, weight, label in SIGNALS:
            if pattern.search(text):
                score += weight
                hits.append(label)

        if path.name in KNOWN_HELPERS:
            score -= 20
            hits.append("known-helper")

        if len(text) > 20000:
            score += 5
            hits.append("large")

        rows.append({"score": score, "path": path, "size": len(text), "hits": hits})

    rows.sort(key=lambda r: (-r["score"], r["path"].name))
    return rows


def classify(rows):
    if not rows:
        return None, "no .py files found"

    top = rows[0]
    if top["score"] < MIN_WINNER:
        return None, f"best candidate scored {top['score']} (need {MIN_WINNER})"

    if len(rows) > 1:
        runner_up = rows[1]
        if top["score"] - runner_up["score"] < MIN_MARGIN:
            return top, (
                f"ambiguous: {top['path'].name} ({top['score']}) vs "
                f"{runner_up['path'].name} ({runner_up['score']})"
            )

    return top, None


def show(rows):
    if not rows:
        print("  no .py files found here.")
        return

    width = max(len(r["path"].name) for r in rows)
    print(f"  {'file'.ljust(width)}  {'score':>5}  {'bytes':>7}  signals")
    print(f"  {'-' * width}  {'-' * 5}  {'-' * 7}  {'-' * 30}")
    for r in rows:
        signals = ", ".join(r["hits"]) or "-"
        print(f"  {r['path'].name.ljust(width)}  {r['score']:>5}  {r['size']:>7}  {signals}")


def patch_dockerfile(root: Path, entry: str):
    dockerfile = root / "Dockerfile"
    if not dockerfile.exists():
        print(f"  no Dockerfile - set your start command to: python -u {entry}")
        return

    original = dockerfile.read_text(encoding="utf-8")
    pattern = re.compile(r'(CMD\s*\[\s*"python"\s*,\s*"-u"\s*,\s*")([\w.\-]+\.py)("\s*\])')
    if not pattern.search(original):
        print(f'  Dockerfile CMD not in expected form - set it to: CMD ["python", "-u", "{entry}"]')
        return

    updated = pattern.sub(lambda m: m.group(1) + entry + m.group(3), original)
    if updated == original:
        print(f"  Dockerfile already points at {entry}")
        return

    dockerfile.write_text(updated, encoding="utf-8")
    print(f"  Dockerfile CMD -> {entry}")


def inventory(root: Path):
    print("\n  folder inventory")

    data_dir = root / "data"
    if data_dir.is_dir():
        files = sorted(p.name for p in data_dir.iterdir() if p.is_file())
        print(f"  data/ -> {len(files)} file(s) (included in image, seeds /var/data)")
    else:
        print("  data/ -> missing, first deploy starts empty")

    for name in ("config.json", "authorized_users.json", "bot_stats.json",
                 "redeem_codes.json", "bans.json", "audit_log.json"):
        if (root / name).exists():
            print(f"  {name} -> kept (migration source)")

    req = root / "requirements.txt"
    if req.exists():
        body = req.read_text(encoding="utf-8", errors="replace")
        missing = [p for p in ("python-telegram-bot", "selenium",
                               "undetected-chromedriver", "aiohttp", "httpx")
                   if p not in body]
        if missing:
            print(f"  requirements.txt -> missing: {', '.join(missing)}")
        else:
            print("  requirements.txt -> all expected packages present")

    if (root / "__pycache__").is_dir():
        print("  __pycache__ -> delete")
    if (root / "captcha_retry.png").exists():
        print("  captcha_retry.png -> delete (runtime artifact)")


def main():
    ap = argparse.ArgumentParser(description="Find the real bot entry file.")
    ap.add_argument("--dir", default=".", help="project directory (default: current)")
    ap.add_argument("--apply", action="store_true", help="move losers to legacy/ and rename winner")
    ap.add_argument("--rename", default="main.py", help="name to give the winner (default: main.py)")
    ap.add_argument("--force", action="store_true", help="proceed even when the result is ambiguous")
    ap.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    args = ap.parse_args()

    root = Path(args.dir).resolve()
    if not root.is_dir():
        print(f"not a directory: {root}")
        return 1

    print(f"scanning {root}\n")
    rows = scan(root)
    show(rows)

    winner, note = classify(rows)
    if note:
        print(f"\n  {note}")
    if winner is None:
        print("\n  no confident entry point. Pick manually with --force + rename.")
        inventory(root)
        return 1 if not rows else 0

    if note and not args.force:
        print("\n  re-run with --force to proceed anyway.")
        return 0

    entry = winner["path"]
    print(f"\n  entry point: {entry.name} (score {winner['score']})")

    losers = [
        r["path"] for r in rows
        if r["path"] != entry
        and r["score"] > 0
        and ("ApplicationBuilder" in r["hits"] or "run_polling" in r["hits"])
    ]
    if losers:
        print("  duplicates to archive: " + ", ".join(p.name for p in losers))
    else:
        print("  no duplicate bot files")

    final_name = args.rename if entry.name != args.rename else entry.name
    if entry.name != final_name:
        print(f"  rename: {entry.name} -> {final_name}")

    inventory(root)

    if not args.apply:
        print("\n  dry run. re-run with --apply to make changes.")
        return 0

    if not args.yes:
        answer = input("\n  apply these changes? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("  aborted.")
            return 0

    legacy = root / "legacy"
    if losers:
        legacy.mkdir(exist_ok=True)
        for path in losers:
            target = legacy / path.name
            if target.exists():
                target = legacy / f"{path.stem}.dup{path.suffix}"
            shutil.move(str(path), str(target))
            print(f"  moved {path.name} -> legacy/{target.name}")

    if entry.name != final_name:
        target = root / final_name
        if target.exists():
            print(f"  ! {final_name} already exists, leaving {entry.name} alone")
            final_name = entry.name
        else:
            shutil.move(str(entry), str(target))
            print(f"  renamed {entry.name} -> {final_name}")

    patch_dockerfile(root, final_name)
    print("\n  done. next: overwrite requirements.txt, then deploy.")
    return 0


if __name__ == "__main__":
    sys.exit(main())