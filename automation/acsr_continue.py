import sys
import os
import json
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select

from tempmail import get_otp_from_first_email, read_message, extract_specific_link, get_messages
from datetime import datetime

from automation.captcha import download_captcha

# ---------------------------------------------------------------- config
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")

LINK_WAIT_SECONDS = int(os.environ.get("ACSR_LINK_WAIT", "600"))
LINK_POLL_SECONDS = int(os.environ.get("ACSR_LINK_POLL", "10"))


def clean_text(text):
    """Remove non-BMP characters ChromeDriver cannot type."""
    if not text:
        return ""
    return "".join(ch for ch in str(text) if ord(ch) <= 0xFFFF)


def get_month_name(date_str):
    try:
        date_obj = datetime.strptime(date_str, "%m/%d/%Y")
        return date_obj.strftime("%B"), str(date_obj.day), str(date_obj.year)
    except (ValueError, TypeError, AttributeError):
        return "May", "5", "1989"


def should_save_emails():
    """True when config says to archive fetched mail."""
    for path in (os.path.join(DATA_DIR, "config.json"), os.path.join(BASE_DIR, "config.json")):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return bool(json.load(fh).get("save_emails_to_file", False))
        except (OSError, json.JSONDecodeError):
            continue
    return False


# ---------------------------------------------------------------- locating
def _first(driver, candidates, timeout=8, log=print):
    """Return (element, locator) for the first candidate that appears, else (None, None)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for how, what in candidates:
            try:
                for el in driver.find_elements(how, what):
                    if el.is_displayed():
                        return el, f"{how}={what}"
            except Exception:
                pass
        time.sleep(0.3)
    return None, None


def _click_product(driver, names, ids, log=print):
    """Tick a product option by id, then radio value, then visible label.

    Returns False when the option is simply absent — callers continue either way.
    """
    for pid in ids:
        for el in driver.find_elements(By.ID, pid):
            try:
                if not el.is_selected():
                    el.click()
                log(f"☑️ {pid} selected")
                return True
            except Exception:
                pass

    for name in names:
        for el in driver.find_elements(By.CSS_SELECTOR, f"input[type=radio][value='{name}']"):
            try:
                el.click()
                log(f"☑️ radio value={name} selected")
                return True
            except Exception:
                pass

    for name in names:
        xpath = (
            "//label[contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', "
            f"'abcdefghijklmnopqrstuvwxyz'), '{name.lower()}')]"
        )
        for el in driver.find_elements(By.XPATH, xpath):
            try:
                el.click()
                log(f"☑️ label '{name}' selected")
                return True
            except Exception:
                pass

    log(f"⚠️ no option for {names[0]} — skipping")
    return False


def _fill(driver, candidates, value, timeout=10):
    """Locate a field, clear it, type value. Raises LookupError if absent."""
    el, _ = _first(driver, candidates, timeout=timeout)
    if el is None:
        raise LookupError(candidates[0][1])
    el.clear()
    text = clean_text(value)
    if text:
        el.send_keys(text)
    return el


# ---------------------------------------------------------------- mail
def _wait_for_otp(driver, token, wait=LINK_WAIT_SECONDS, poll=LINK_POLL_SECONDS):
    """Poll the mailbox until a plausible numeric code shows up."""
    deadline = time.time() + wait
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        try:
            found = get_otp_from_first_email(token)
        except Exception as exc:
            print(f"⚠️ OTP attempt {attempt} errored: {exc}")
            found = None
        if found:
            text = str(found).strip()
            if text.isdigit() and 4 <= len(text) <= 8:
                print(f"📥 OTP received on attempt {attempt}.")
                return text
            print(f"🔎 Attempt {attempt} returned {text!r}, still looking.")
        time.sleep(poll)
    return None


def _wait_for_link(driver, token, wait=LINK_WAIT_SECONDS, poll=LINK_POLL_SECONDS):
    """Poll until the reset mail arrives, then extract its link."""
    deadline = time.time() + wait
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        print(f"📧 Mailbox check {attempt}…")
        try:
            emails = get_messages(token) or []
        except Exception as exc:
            print(f"⚠️ Mailbox read failed: {exc}")
            emails = []

        # the security notice lands first, the reset mail is the second
        if len(emails) >= 2:
            print(f"✅ {len(emails)} mails present.")
            if should_save_emails():
                _archive(token, emails)
            try:
                body = read_message(token, emails[0]["id"])
                link = extract_specific_link(body.get("text") or "")
            except Exception as exc:
                print(f"⚠️ Could not read the reset mail: {exc}")
                link = None
            if link:
                print("🔗 Reset link found.")
                return link
            print("❌ Mail present but no link matched — still polling.")
        time.sleep(poll)
    return "ERROR: reset mail never arrived"


def _archive(token, emails):
    """Dump fetched mail under DATA_DIR for debugging."""
    try:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(DATA_DIR, f"emails_{stamp}.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f"ARCHIVE {stamp} — {len(emails)} mails\n\n")
            for i, mail in enumerate(emails, 1):
                fh.write(f"--- #{i} ---\n{mail.get('subject')}\n")
                try:
                    body = read_message(token, mail["id"])
                    fh.write((body.get("text") or "")[:4000] + "\n\n")
                except Exception as exc:
                    fh.write(f"(unreadable: {exc})\n\n")
        print(f"📝 Mail archived to {path}")
    except Exception as exc:
        print(f"⚠️ Archive failed: {exc}")


# ---------------------------------------------------------------- flow
def continue_acsr_flow(driver, account_info, token, captcha_text):
    wait = WebDriverWait(driver, 20)

    try:
        # ---- CAPTCHA
        captcha_input, _ = _first(
            driver,
            [(By.XPATH, '//input[contains(@id, "SolutionElement")]'),
             (By.CSS_SELECTOR, 'input[name="Solution"]')],
            timeout=10,
        )
        if captcha_input is None:
            print("❌ CAPTCHA input not found.")
            return "ERROR: CAPTCHA input not on page"

        captcha_input.clear()
        captcha_input.send_keys(clean_text(captcha_text))
        captcha_input.send_keys(Keys.RETURN)
        print("📨 CAPTCHA submitted. Waiting for OTP input field...")

        code_input, _ = _first(driver, [(By.ID, "iOttText")], timeout=10)
        if code_input is None:
            print("❌ CAPTCHA rejected, no OTP field appeared.")
            try:
                shot = download_captcha(driver)
                with open(os.path.join(DATA_DIR, "captcha_retry.png"), "wb") as fh:
                    fh.write(shot.read())
            except Exception as exc:
                print(f"❌ Could not grab the replacement CAPTCHA: {exc}")
                return "CAPTCHA_DOWNLOAD_FAILED"
            return "CAPTCHA_RETRY_NEEDED"
        print("✅ CAPTCHA accepted.")

        # ---- OTP
        print("⌛ Waiting for OTP via tempmail...")
        otp = _wait_for_otp(driver, token)
        if not otp:
            return "ERROR: OTP never arrived"

        code_input, _ = _first(driver, [(By.ID, "iOttText")], timeout=10)
        if code_input is None:
            return "ERROR: OTP field vanished before submission"
        code_input.clear()
        code_input.send_keys(clean_text(otp))
        code_input.send_keys(Keys.RETURN)
        print("🔐 OTP submitted.")
        time.sleep(2)

        # ---- name
        print("🧾 Filling name...")
        name_cleaned = clean_text(account_info.get("name") or "User")
        first, last = name_cleaned.split(maxsplit=1) if " " in name_cleaned else (name_cleaned, "Last")
        _fill(driver, [(By.ID, "FirstNameInput")], first)
        _fill(driver, [(By.ID, "LastNameInput")], last)

        # ---- DOB
        month, day, year = get_month_name(account_info.get("dob"))
        if not all([month, day, year]):
            return "ERROR: missing DOB"

        for field_id, value in (
            ("BirthDate_dayInput", day),
            ("BirthDate_monthInput", month),
            ("BirthDate_yearInput", year),
        ):
            el, _ = _first(driver, [(By.ID, field_id)], timeout=10)
            if el is None:
                return f"ERROR: {field_id} missing"
            Select(el).select_by_visible_text(value)
        print(f"📆 DOB filled: {day}/{month}/{year}")

        # ---- region
        _fill(driver, [(By.ID, "CountryInput")], account_info.get("region") or "")
        print("🌍 Region filled.")
        time.sleep(1)

        # nudge validation with a change event
        driver.find_element(By.ID, "FirstNameInput").send_keys(Keys.RETURN)
        time.sleep(1)

        # ---- old password
        print("🔐 Entering old password...")
        _fill(
            driver,
            [(By.CSS_SELECTOR, 'input[data-nuid="PreviousPasswordInput"]'),
             (By.ID, "PreviousPasswordInput")],
            account_info.get("password") or "",
        )
        print("✅ Old password entered.")
        time.sleep(2)

        # ---- products, both optional
        _click_product(driver, ["Skype"], ["ProductOptionSkype"])
        _click_product(driver, ["Xbox"], ["ProductOptionXbox"])

        driver.find_element(
            By.CSS_SELECTOR, 'input[data-nuid="PreviousPasswordInput"]'
        ).send_keys(Keys.RETURN)
        time.sleep(2)

        # ---- Skype block, only if the form asked
        skype_name, _ = _first(driver, [(By.ID, "SkypeNameInput")], timeout=6)
        if skype_name is not None:
            _fill(driver, [(By.ID, "SkypeNameInput")], account_info.get("skype_id") or "")
            skype_email = _fill(
                driver,
                [(By.ID, "SkypeAccountCreateEmailInput")],
                account_info.get("skype_email") or "",
            )
            print("🔑 Skype info filled.")
            skype_email.send_keys(Keys.RETURN)
            time.sleep(2)
        else:
            print("⚠️ no Skype block — continuing")

        # ---- Xbox block, only if the form asked
        xbox_radio, _ = _first(
            driver,
            [(By.ID, "XboxOneOption"),
             (By.CSS_SELECTOR, 'input[type=radio][value="XboxOne"]')],
            timeout=6,
        )
        if xbox_radio is not None:
            try:
                if not xbox_radio.is_selected():
                    xbox_radio.click()
            except Exception:
                pass
            print("✅ Xbox One selected.")
            time.sleep(1)

            gamertag = _fill(
                driver, [(By.ID, "XboxGamertagInput")], account_info.get("gamertag") or ""
            )
            gamertag.send_keys(Keys.RETURN)
            print("✅ Gamertag submitted.")
        else:
            print("⚠️ no Xbox block — continuing")

        time.sleep(1)

        # ---- rate limit
        hit, _ = _first(
            driver,
            [(By.XPATH,
              "//div[contains(text(), 'reached the limit for account recovery requests')]")],
            timeout=5,
        )
        if hit is not None:
            print("❌ Too many recovery requests today.")
            return "ERROR: daily recovery limit reached"

        # ---- reset link
        return _wait_for_link(driver, token)

    except LookupError as exc:
        print(f"❌ Selector gone: {exc}")
        return f"ERROR: selector {exc} not found"
    except Exception as exc:
        print(f"❌ Error while continuing ACSR flow: {type(exc).__name__}: {exc}")
        first_line = str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__
        return f"ERROR: {first_line}"
