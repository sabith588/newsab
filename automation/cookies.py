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
    if d.endswith("microsoftonline.com"):
        return "https://login.microsoftonline.com/"
    if d.endswith("microsoft.com"):
        return "https://account.microsoft.com/"
    return "https://login.live.com/"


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
                val = int(float(val))
            except (TypeError, ValueError):
                continue
            if val <= now:
                continue  # expired: resend as a session cookie
        if key in ("secure", "httpOnly"):
            val = bool(val)
        out[key] = val
    out.setdefault("domain", ".live.com")
    out.setdefault("path", "/")
    return out


def _buckets(cookies):
    out = {}
    for cookie in cookies:
        out.setdefault(host_for(cookie["domain"]), []).append(cookie)
    return out


def _identity(cookies):
    email = cid = None
    for cookie in cookies:
        if cookie["name"] == "MSPPre" and not email:
            email = unquote(cookie["value"].split("|")[0])
        elif cookie["name"] == "MSPCID" and not cid:
            cid = cookie["value"]
    return email, cid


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


def _password_fields(driver):
    out = []
    for element in driver.find_elements(By.CSS_SELECTOR, "input[type='password']"):
        try:
            if element.is_displayed():
                out.append(element)
        except WebDriverException:
            pass
    return out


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
            if len(_password_fields(driver)) < 2:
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
            driver.get("https://account.microsoft.com/profile")
        except TimeoutException:
            pass
        time.sleep(3)

        if driver.find_elements(By.LINK_TEXT, "Sign in"):
            return {"error": "session_invalid", "email": email, "cid": cid}

        info = {"email": email, "cid": cid}
        info.update(_profile(driver))
        print(f"[cookies] session valid for {email}")

        try:
            driver.get("https://account.live.com/password/Change")
        except TimeoutException:
            pass
        time.sleep(4)

        fields = _password_fields(driver)
        if not fields:
            return {"error": "form_not_found", "screenshot": _screenshot(driver, uid), **info}

        if len(fields) >= 3:
            return {"error": "current_password_required", **info}
        if len(fields) < 2:
            return {"error": "form_not_found", "screenshot": _screenshot(driver, uid), **info}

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
            return {"error": "rejected", "screenshot": _screenshot(driver, uid), **info}
        return {"error": "unverified", "screenshot": _screenshot(driver, uid), **info}

    finally:
        try:
            driver.quit()
        except Exception:
            pass
