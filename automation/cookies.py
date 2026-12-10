"""Change an account password from an exported cookie jar."""

import json
import os
import time
from urllib.parse import unquote

import pycountry
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.common.exceptions import TimeoutException, WebDriverException

from automation.driver import create_driver

ALLOWED = {"name", "value", "path", "domain", "secure", "httpOnly", "expiry", "sameSite"}
SAMESITE = {
    "no_restriction": "None", "none": "None",
    "lax": "Lax", "strict": "Strict", "unspecified": None,
}
COUNTRIES = {country.name for country in pycountry.countries}

CHANGE_URL = "https://account.live.com/password/Change"
PROOFS_URL = "https://account.live.com/proofs/manage"
PROFILE_URL = "https://account.microsoft.com/profile"
LOGIN_URL = "https://login.live.com/"

HOSTS = (
    ("microsoftonline.com", "https://login.microsoftonline.com/"),
    ("live.com", "https://account.live.com/"),
    ("microsoft.com", "https://account.microsoft.com/"),
)

CHOOSER_SELECTORS = (
    "//div[@data-testid='tile']",
    "//div[@role='button']",
    "//div[contains(@class,'tile')]",
)
EMAIL_SELECTORS = ("#usernameEntry", "#i0116", "input[name='loginfmt']", "input[type='email']")
PROMPT_LABELS = ("Yes", "Continue", "Stay signed in", "Next")

DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"
)


def clean_text(text):
    if not text:
        return ""
    return "".join(ch for ch in str(text) if ord(ch) <= 0xFFFF)


def parse_cookies(raw):
    raw = (raw or "").strip()
    if not raw:
        return []

    if raw.startswith("["):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return []

    out = []
    for line in raw.splitlines():
        line = line.strip("\r")
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _flag, path, secure, expiry, name, value = parts[:7]
        out.append({
            "domain": domain,
            "path": path or "/",
            "secure": secure.upper() == "TRUE",
            "expiry": int(expiry) if expiry.isdigit() else None,
            "name": name,
            "value": value,
        })
    return out


def host_for(domain):
    d = (domain or "").lstrip(".").lower()
    for suffix, host in HOSTS:
        if d.endswith(suffix):
            return host
    return LOGIN_URL


def normalize(cookie, now):
    out = {}
    for key, val in cookie.items():
        if key not in ALLOWED:
            continue
        if key == "sameSite":
            val = SAMESITE.get(str(val).lower(), val)
            if val is None:
                continue
        if key == "expiry":
            try:
                stamp = int(float(val))
            except (TypeError, ValueError):
                stamp = None
            if stamp and stamp > now:
                out["expiry"] = stamp
            # stale or zero -> leave the key off so it is sent as a session cookie
            continue
        if key in ("secure", "httpOnly"):
            val = bool(val)
        out[key] = val

    if out.get("name", "").startswith("__Host-"):
        # __Host- must be host-only, so it has to be added on the host that owns
        # it (account.live.com). host_for() buckets .live.com there, and dropping
        # the domain keeps Selenium from rewriting it as a domain cookie.
        out.pop("domain", None)
        out["path"] = "/"
        out["secure"] = True
    else:
        out.setdefault("domain", ".live.com")
        out.setdefault("path", "/")
    return out


def _buckets(cookies):
    out = {}
    for cookie in cookies:
        out.setdefault(host_for(cookie.get("domain")), []).append(cookie)
    return out


def _identity(cookies):
    email = cid = None
    for cookie in cookies:
        if cookie["name"] == "MSPPre" and not email:
            email = unquote(cookie["value"].split("|")[0])
        elif cookie["name"] == "MSPCID" and not cid:
            cid = cookie["value"]
    return email, cid


def _visible_password_fields(driver):
    out = []
    try:
        elements = driver.find_elements(By.CSS_SELECTOR, "input[type='password']")
    except WebDriverException:
        return out
    for element in elements:
        try:
            if element.is_displayed():
                out.append(element)
        except WebDriverException:
            pass
    return out


def _wait_fields(driver, timeout=8):
    """Poll until at least two password fields are up, then return what we have."""
    deadline = time.time() + timeout
    fields = _visible_password_fields(driver)
    while time.time() < deadline and len(fields) < 2:
        time.sleep(0.5)
        fields = _visible_password_fields(driver)
    return fields


def _wait_ready(driver, timeout=20):
    """Let the SPA finish booting before we start counting elements."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if driver.execute_script("return document.readyState") == "complete":
                return True
        except WebDriverException:
            pass
        time.sleep(0.5)
    return False


def _submit_email(driver, email):
    for selector in EMAIL_SELECTORS:
        try:
            field = driver.find_element(By.CSS_SELECTOR, selector)
            if not field.is_displayed() or field.get_attribute("value"):
                continue
            field.clear()
            field.send_keys(clean_text(email))
            field.send_keys(Keys.RETURN)
            print("[cookies] filled email on sign-in page")
            time.sleep(3)
            return True
        except WebDriverException:
            continue
    return False


def _settle(driver, email, timeout=25):
    """Clear pickers, consent prompts and sign-in forms.

    Returns "form" on a usable password field, "done" once the change landed,
    "timeout" otherwise.
    """
    deadline = time.time() + timeout
    tried_email = False

    while time.time() < deadline:
        if _visible_password_fields(driver):
            return "form"

        try:
            source = driver.page_source.lower()
        except WebDriverException:
            source = ""
        if "password has been changed" in source or "your password was changed" in source:
            return "done"

        clicked = False
        for selector in CHOOSER_SELECTORS:
            try:
                for element in driver.find_elements(By.XPATH, selector):
                    try:
                        if not element.is_displayed():
                            continue
                        if email.lower() not in (element.text or "").lower():
                            continue
                        element.click()
                        print(f"[cookies] picked account tile via {selector}")
                        clicked = True
                        time.sleep(3)
                        break
                    except WebDriverException:
                        continue
            except WebDriverException:
                continue
            if clicked:
                break
        if clicked:
            continue

        if not tried_email and _submit_email(driver, email):
            tried_email = True
            continue

        for label in PROMPT_LABELS:
            try:
                for element in driver.find_elements(
                    By.XPATH,
                    f"//button[normalize-space()='{label}'] | "
                    f"//*[@role='button'][normalize-space()='{label}']",
                ):
                    try:
                        if not element.is_displayed():
                            continue
                        element.click()
                        print(f"[cookies] dismissed prompt: {label}")
                        clicked = True
                        time.sleep(2)
                        break
                    except WebDriverException:
                        continue
            except WebDriverException:
                continue
            if clicked:
                break

        if not clicked:
            time.sleep(1)

    return "timeout"


def _profile(driver):
    info = {"name": None, "dob": None, "region": None}
    try:
        info["name"] = driver.find_element(
            By.ID, "profile.profile-page.personal-section.full-name"
        ).text.strip()
    except WebDriverException:
        pass
    try:
        for span in driver.find_elements(By.CSS_SELECTOR, "span.fui-Text"):
            text = span.text.strip()
            if not text:
                continue
            if not info["dob"] and "/" in text and len(text.split("/")) == 3:
                info["dob"] = text.split(";")[0].strip()
            elif not info["region"] and text in COUNTRIES:
                info["region"] = text
            if info["dob"] and info["region"]:
                break
    except WebDriverException:
        pass
    return info


def _submit(driver, last_field):
    for selector in ("#iSignIn", "button[type='submit']", "input[type='submit']"):
        try:
            button = driver.find_element(By.CSS_SELECTOR, selector)
            if button.is_displayed() and button.is_enabled():
                button.click()
                return
        except WebDriverException:
            continue
    last_field.send_keys(Keys.RETURN)


def _await_result(driver, timeout=25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if len(_visible_password_fields(driver)) < 2:
                return True
        except WebDriverException:
            pass
        try:
            source = driver.page_source.lower()
        except WebDriverException:
            source = ""
        if "password has been changed" in source or "your password was changed" in source:
            return True
        for marker in (
            "isn't correct", "is not correct", "doesn't meet",
            "must be at least", "try another password", "can't use",
        ):
            if marker in source:
                return False
        time.sleep(1)
    return None


def _screenshot(driver, uid):
    path = os.path.join(DATA_DIR, f"cookie_fail_{uid}_{int(time.time())}.png")
    try:
        driver.save_screenshot(path)
        return path
    except Exception:
        return None


def _diag(driver, uid):
    """Log where we actually got stuck, then capture that frame."""
    try:
        print(f"[cookies] stuck on {driver.current_url!r} title={driver.title!r}")
    except WebDriverException:
        pass
    return _screenshot(driver, uid)


def _on_change_page(driver):
    try:
        return "password/change" in (driver.current_url or "").lower()
    except WebDriverException:
        return False


def change_password_with_cookies(cookie_text, new_password, uid=0):
    now = time.time()
    cookies = [normalize(c, now) for c in parse_cookies(cookie_text)]
    if not cookies:
        return {"error": "unparsable"}

    names = {c["name"] for c in cookies}
    if not names & {"__Host-MSAAUTHP", "__Host-MSAAUTH", "MSPAuth"}:
        return {"error": "no_auth_cookie"}

    email, cid = _identity(cookies)
    if not email:
        return {"error": "no_identity"}

    print(f"[cookies] {len(cookies)} cookies for {email}")

    driver = create_driver()
    try:
        # each cookie must be added on the origin that owns it, otherwise the
        # browser rewrites the domain and account.live.com never sees it
        for host, group in _buckets(cookies).items():
            try:
                driver.get(host)
            except TimeoutException:
                pass
            for cookie in group:
                try:
                    driver.add_cookie(cookie)
                except Exception as exc:
                    print(f"[cookies] skip {cookie['name']}: {exc}")

        try:
            driver.get(LOGIN_URL)
        except TimeoutException:
            pass
        _wait_ready(driver, 10)
        time.sleep(2)

        info = {"email": email, "cid": cid}
        fields = []

        for attempt in range(3):
            # /proofs/manage mints the account.live.com proof session; going
            # straight to /password/Change without it lands on a proof page
            # with no password fields at all
            try:
                driver.get(PROOFS_URL)
            except TimeoutException:
                pass
            _wait_ready(driver, 15)
            _settle(driver, email, timeout=10)

            try:
                driver.get(CHANGE_URL)
            except TimeoutException:
                pass
            _wait_ready(driver, 20)

            state = _settle(driver, email)
            fields = _wait_fields(driver, 8)
            print(f"[cookies] attempt {attempt + 1}/3 state={state} fields={len(fields)}")
            if fields or state == "done":
                break

            if _on_change_page(driver):
                time.sleep(3)
                fields = _wait_fields(driver, 8)
                if fields:
                    break

            shot = _diag(driver, uid)
            try:
                driver.get(PROFILE_URL)
                _settle(driver, email, timeout=10)
                info.update(_profile(driver))
            except TimeoutException:
                pass
            if info.get("name"):
                print(f"[cookies] session alive ({info['name']}), retrying")
            time.sleep(3)

        if not fields:
            shot = _diag(driver, uid)
            if not info.get("name"):
                try:
                    driver.get(PROFILE_URL)
                    _settle(driver, email, timeout=10)
                    info.update(_profile(driver))
                except TimeoutException:
                    pass
            if not info.get("name"):
                return {"error": "session_invalid", "screenshot": shot, **info}
            return {"error": "form_not_found", "screenshot": shot, **info}

        # a single box on the change page is the current-password prompt;
        # a single box anywhere else means we got bounced to sign-in
        if len(fields) == 1:
            error = "current_password_required" if _on_change_page(driver) else "session_invalid"
            return {"error": error, "screenshot": _diag(driver, uid), **info}
        if len(fields) >= 3:
            return {"error": "current_password_required", **info}
        if len(fields) < 2:
            return {"error": "form_not_found", "screenshot": _diag(driver, uid), **info}

        fields[0].clear()
        fields[0].send_keys(clean_text(new_password))
        fields[1].clear()
        fields[1].send_keys(clean_text(new_password))
        time.sleep(1)
        _submit(driver, fields[1])
        print("[cookies] submitted")

        verdict = _await_result(driver)
        if verdict is True:
            return {"ok": True, "password": new_password, **info}
        if verdict is False:
            return {"error": "rejected", "screenshot": _diag(driver, uid), **info}
        return {"error": "unverified", "screenshot": _diag(driver, uid), **info}

    finally:
        try:
            driver.quit()
        except Exception:
            pass
