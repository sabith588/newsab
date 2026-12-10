#!/usr/bin/env python3
"""Apply the main.py fixes. Idempotent: skips if already patched."""
import pathlib
import sys

PATH = pathlib.Path("main.py")
s = PATH.read_text()

if "cookie_job" in s and "_active_jobs" in s:
    print("main.py already patched")
    sys.exit(0)


def sub(old, new, count=None):
    global s
    found = s.count(old)
    if count is not None and found != count:
        raise SystemExit(f"expected {count} match(es), found {found} for:\n{old[:120]}")
    if found == 0:
        raise SystemExit(f"no match for:\n{old[:120]}")
    s = s.replace(old, new)


# 1. tolerate a missing CAPTCHA
sub(
    'def _save_captcha(image, uid) -> str:\n    path',
    'def _save_captcha(image, uid) -> str:\n    if image is None:\n        return None\n    path',
)

sub(
    '    with open(session["captcha_file"], "rb") as photo:',
    '    path = session.get("captcha_file")\n'
    '    if not path or not os.path.exists(path):\n'
    '        await app.bot.send_message(session["chat_id"],\n'
    '            "Could not fetch a CAPTCHA image. /cancel and retry.",\n'
    '            parse_mode="HTML")\n'
    '        return\n'
    '    with open(path, "rb") as photo:',
)

# 2. cookie jobs must release the running slot
sub(
    "async def cookie_flow(uid, chat_id, app, cookie_text, newpass):",
    "async def cookie_job(uid, chat_id, app, cookie_text, newpass):\n"
    "    global _active_jobs\n"
    "    _active_jobs += 1\n"
    "    try:\n"
    "        await cookie_flow(uid, chat_id, app, cookie_text, newpass)\n"
    "    except asyncio.CancelledError:\n"
    "        raise\n"
    "    except Exception as exc:\n"
    "        traceback.print_exc()\n"
    "        await _fail(uid, chat_id, app, friendly_error(exc))\n"
    "    finally:\n"
    "        if store.sessions.get(uid):\n"
    "            await _cleanup(uid)\n"
    "        running_tasks.pop(uid, None)\n"
    "        _active_jobs = max(0, _active_jobs - 1)\n"
    "\n"
    "\n"
    "async def cookie_flow(uid, chat_id, app, cookie_text, newpass):",
)

sub(
    "cookie_flow(uid, update.effective_chat.id, context.application,",
    "cookie_job(uid, update.effective_chat.id, context.application,",
)

# 3. verify the reset actually happened
sub(
    "    try:\n"
    "        actual = await run_step(\n"
    '            uid, perform_password_reset, link, session["email"], session.get("desired_password"),\n'
    '            label="reset",\n'
    "        )\n"
    "    except asyncio.TimeoutError:\n"
    '        await _fail(uid, chat_id, app, f"\u23f1 <b>Password reset timed out</b>\\n\\n{c(session[\'email\'])}")\n'
    "        return\n"
    "\n"
    "    if not actual:\n"
    '        await _fail(uid, chat_id, app, f"\u274c <b>Password reset failed</b>\\n\\n{c(session[\'email\'])}")\n'
    "        return\n",
    "    try:\n"
    "        result = await run_step(\n"
    '            uid, perform_password_reset, link, session["email"],\n'
    '            session.get("desired_password"), session.get("password"), label="reset",\n'
    "        )\n"
    "    except asyncio.TimeoutError:\n"
    '        await _fail(uid, chat_id, app, f"\u23f1 <b>Password reset timed out</b>\\n\\n{c(session[\'email\'])}")\n'
    "        return\n"
    "\n"
    "    if not result or not result.get(\"ok\"):\n"
    "        await _fail(uid, chat_id, app,\n"
    '                    f"\u274c <b>Password reset failed</b>\\n\\n{c(session[\'email\'])}\\n\\n"\n'
    '                    f"{h((result or {}).get(\'error\', \'unknown\'))}")\n'
    "        return\n"
    "\n"
    '    actual = result["password"]\n',
)

# 4. global concurrency cap
sub(
    "running_tasks = {}",
    'running_tasks = {}\n'
    'MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "1"))\n'
    "_active_jobs = 0",
)

sub(
    "async def job_wrapper(uid, email, password, newpass, chat_id, app):\n"
    '    cap = float(store.config.get("job_timeout", 1800))',
    "async def job_wrapper(uid, email, password, newpass, chat_id, app):\n"
    "    global _active_jobs\n"
    "    _active_jobs += 1\n"
    '    cap = float(store.config.get("job_timeout", 1800))',
)

sub(
    "    finally:\n"
    "        if store.sessions.get(uid):\n"
    "            await _cleanup(uid)\n"
    "        running_tasks.pop(uid, None)",
    "    finally:\n"
    "        if store.sessions.get(uid):\n"
    "            await _cleanup(uid)\n"
    "        running_tasks.pop(uid, None)\n"
    "        _active_jobs = max(0, _active_jobs - 1)",
)

sub(
    "    if uid in running_tasks:\n"
    "        await update.effective_message.reply_text(\n"
    '            "\u2699\ufe0f You already have a job running. <code>/cancel</code> first.", parse_mode="HTML"\n'
    "        )\n"
    "        return",
    "    if uid in running_tasks:\n"
    "        await update.effective_message.reply_text(\n"
    '            "\u2699\ufe0f You already have a job running. <code>/cancel</code> first.", parse_mode="HTML"\n'
    "        )\n"
    "        return\n"
    "    if _active_jobs >= MAX_CONCURRENT_JOBS and not is_admin(uid):\n"
    '        await update.effective_message.reply_text("\u23f3 Server busy, try again shortly.")\n'
    "        return",
)

sub(
    "        if uid in running_tasks:\n"
    '            await msg.reply_text("\u2699\ufe0f Job running. <code>/cancel</code> first.", parse_mode="HTML")\n'
    "            return",
    "        if uid in running_tasks:\n"
    '            await msg.reply_text("\u2699\ufe0f Job running. <code>/cancel</code> first.", parse_mode="HTML")\n'
    "            return\n"
    "        if _active_jobs >= MAX_CONCURRENT_JOBS and not is_admin(uid):\n"
    '            await msg.reply_text("\u23f3 Server busy, try again shortly.")\n'
    "            return",
)

sub(
    "    if uid in running_tasks:\n"
    '        await update.effective_message.reply_text("\u2699\ufe0f Job running. <code>/cancel</code> first.", parse_mode="HTML")\n'
    "        return",
    "    if uid in running_tasks:\n"
    '        await update.effective_message.reply_text("\u2699\ufe0f Job running. <code>/cancel</code> first.", parse_mode="HTML")\n'
    "        return\n"
    "    if _active_jobs >= MAX_CONCURRENT_JOBS and not is_admin(uid):\n"
    '        await update.effective_message.reply_text("\u23f3 Server busy, try again shortly.")\n'
    "        return",
)

# 5. heartbeat for the watchdog
sub(
    "            await asyncio.sleep(60)\n"
    '            warn_window = float(store.config.get("expiry_warning_hours", 24)) * 3600',
    "            await asyncio.sleep(60)\n"
    '            with open(os.path.join(DATA_DIR, "heartbeat"), "w") as fh:\n'
    "                fh.write(str(int(now())))\n"
    '            warn_window = float(store.config.get("expiry_warning_hours", 24)) * 3600',
)

PATH.write_text(s)
print("main.py patched")
