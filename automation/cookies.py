"""Change an account password from an exported cookie jar.

Every navigation goes through login.live.com. account.microsoft.com is a dead
host on GitHub runners (h1 times out, h2 resets), so RP hosts are only used as
a post-login destination, never as the injection target.
"""

import json
import os
import time
from urllib.parse import unquote

import pycountry
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.common.exceptions import (
    InvalidCookieDomainException,
    TimeoutException,
    UnableToSetCookieException,
    WebDriverException,
)

from automation.driver import create_driver

ALLOWED = {"name", "value", "path", "domain", "secure", "httpOnly", "expiry", "sameSite"}
SAMESITE = {
    "no_restriction": "None", "none": "None",
    "lax": "Lax", "strict": "Strict", "unspecified": None,
}
COUNTRIES = {country.name for country in pycountry.countries}

# One injection host. Everything the flow needs lives on live.com.
AUTH_HOST = "https://login.live.com/"
CHANGE_URL = "https://account.live.com/password/Change"
PROOFS_URL = "https://account.live.com/proofs/manage"
SUMMARY_URL = "https://account.live.com/summarypage.aspx"
LOGIN_URL = AUTH_HOST

PROFILE_LOAD_TIMEOUT = 12
SUMMARY_LOAD_TIMEOUT = 20
MAIN_LOAD_TIMEOUT = 45
INJECT_TIMEOUT = 25

HOSTS = (
    ("live.com", "https://account.live.com/"),
    ("microsoftonline.com", "https://login.microsoftonline.com/"),
    ("microsoft.com", "https://account.microsoft.com/"),
)

CHOOSER_SELECTORS = (
    "//div[@data-testid='tile']",
    "//div[@role='button']",
    "//div[contains(@class,'tile')]",
)
EMAIL_SELECTORS = ("#usernameEntry", "#i0116", "input[name='loginfmt']", "input[type='email']")
PROMPT_LABELS = ("Yes", "Continue", "Stay signed in", "Next")

NAME_SELECTORS = (
    "#fullName",
    "span#fullName",
    "#displayName",
    "span.DisplayName",
    "div[class*='DisplayName']",
)

FIDO_URL_MARKERS = ("bridge/fido", "/fido")
FIDO_TITLE_MARKERS = ("get your phone ready", "sign in with your phone")
FIDO_ESCAPES = (
    "Use your password instead",
    "Other ways to sign in",
    "Sign in another way",
    "Skip for now",
    "Cancel",
)

NET_ERROR_MARKERS = (
    "this site can't be reached",
    "this site can’t be reached",
    "err_name_not_resolved",
    "err_connection",
    "err_timed_out",
    "err_internet_disconnected",
    "err_address_unreachable",
)

DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"
)


def clean_text(text):
    if not text:
        return ""
    return "".join(ch for ch in str(text) if ord(ch) <= 0xFFFF)


def parse_cookies(raw):
    """Accept a Netscape cookie file (tab separated, 7 columns) or a JSON array."""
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
    """Injection host. Always live.com for the MS estate; RP hosts time out."""
    return AUTH_HOST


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
            continue
        if key in ("secure", "httpOnly"):
            val = bool(val)
        out[key] = val

    if out.get("name", "").startswith("__Host-"):
        out.pop("domain", None)
        out["path"] = "/"
        out["secure"] = True
    else:
        out.setdefault("domain", ".live.com")
        out.setdefault("path", "/")
    return out


def _buckets(cookies):
    """Single bucket. Splitting by host is what surfaced as 'network error'."""
    return {AUTH_HOST: list(cookies)}


def _identity(cookies):
    email = cid = None
    for cookie in cookies:
        if cookie.get("name") == "MSPPre" and not email:
            email = unquote(str(cookie.get("value", "")).split("|")[0])
        elif cookie.get("name") == "MSPCID" and not cid:
            cid = cookie.get("value")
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


def _wait_fields(driver, timeout=10):
    deadline = time.time() + timeout
    fields = _visible_password_fields(driver)
    while time.time() < deadline and len(fields) < 2:
        time.sleep(0.5)
        fields = _visible_password_fields(driver)
    return fields


def _wait_ready(driver, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if driver.execute_script("return document.readyState") == "complete":
                return True
        except WebDriverException:
            pass
        time.sleep(0.5)
    return False


def _page(driver):
    try:
        return (driver.current_url or ""), (driver.title or "")
    except WebDriverException:
        return "", ""


def _is_fido(driver):
    url, title = _page(driver)
    url, title = url.lower(), title.lower()
    return any(m in url for m in FIDO_URL_MARKERS) or any(m in title for m in FIDO_TITLE_MARKERS)


def _is_net_error(driver):
    """Must tolerate page_source throwing on an errored page, or every real
    failure is reported as 'not a network error'."""
    try:
        source = driver.page_source.lower()
    except WebDriverException as exc:
        print(f"[cookies] page_source unreadable: {type(exc).__name__}: {exc}")
        return True
    if not source.strip():
        return True
    return any(marker in source for marker in NET_ERROR_MARKERS)


def _escape_fido(driver):
    if not _is_fido(driver):
        return False
    for label in FIDO_ESCAPES:
        try:
            for element in driver.find_elements(
                By.XPATH,
                f"//button[normalize-space()='{label}'] | "
                f"//a[normalize-space()='{label}'] | "
                f"//*[@role='button'][normalize-space()='{label}'] | "
                f"//*[@id='idBtn_Back']",
            ):
                try:
                    if not element.is_displayed():
                        continue
                    element.click()
                    print(f"[cookies] escaped fido via {label!r}")
                    time.sleep(3)
                    return True
                except WebDriverException:
                    continue
        except WebDriverException:
            continue
    try:
        driver.get(LOGIN_URL)
        _wait_ready(driver, 15)
        print("[cookies] fido bridge unreachable, reset to sign-in")
        return True
    except TimeoutException:
        return False


def _goto(driver, url, tries=2, ready=20, load_timeout=MAIN_LOAD_TIMEOUT):
    try:
        driver.set_page_load_timeout(load_timeout)
    except WebDriverException:
        pass
    try:
        for attempt in range(tries):
            try:
                driver.get(url)
                _wait_ready(driver, ready)
                if not _is_net_error(driver):
                    return True
                print(f"[cookies] network error on {url} (try {attempt + 1}/{tries})")
            except TimeoutException:
                print(f"[cookies] timeout loading {url} (try {attempt + 1}/{tries})")
            if attempt + 1 < tries:
                time.sleep(2)
        return False
    finally:
        try:
            driver.set_page_load_timeout(MAIN_LOAD_TIMEOUT)
        except WebDriverException:
            pass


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
    deadline = time.time() + timeout
    tried_email = False

    while time.time() < deadline:
        if _visible_password_fields(driver):
            return "form"

        try:
            source = driver.page_source.lower()
        except WebDriverException as exc:
            print(f"[cookies] settle page_source failed: {type(exc).__name__}")
            return "net"
        if "password has been changed" in source or "your password was changed" in source:
            return "done"

        if _is_fido(driver):
            if _escape_fido(driver):
                continue
            return "fido"

        if any(marker in source for marker in NET_ERROR_MARKERS):
            return "net"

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
                        print("[cookies] clicked account tile")
                        clicked = True
                        time.sleep(2)
                        break
                    except WebDriverException:
                        continue
            except WebDriverException:
                continue
            if clicked:
                break

        if clicked:
            continue

        if not tried_email and EMAIL_SELECTORS and any(
            s.lstrip("#") in source or "loginfmt" in source for s in EMAIL_SELECTORS
        ):
            if _submit_email(driver, email):
                tried_email = True
                time.sleep(3)
                continue

        for label in PROMPT_LABELS:
            try:
                for element in driver.find_elements(
                    By.XPATH,
                    f"//button[normalize-space()='{label}'] | "
                    f"//input[@type='submit'][@value='{label}']",
                ):
                    try:
                        if not element.is_displayed():
                            continue
                        element.click()
                        print(f"[cookies] pressed {label!r}")
                        clicked = True
                        time.sleep(2)
                        break
                    except WebDriverException:
                        continue
            except WebDriverException:
                continue
            if clicked:
                break

        time.sleep(1)

    return "timeout"


def inject_cookies(driver, cookies, email=None):
    """Land on the auth host, add every cookie, refresh. Returns (added, failed)."""
    if not _goto(driver, AUTH_HOST, tries=3, ready=INJECT_TIMEOUT, load_timeout=INJECT_TIMEOUT):
        raise RuntimeError(f"could not reach {AUTH_HOST} to inject cookies")

    if email:
        _submit_email(driver, email)
        time.sleep(2)

    added = failed = 0
    for cookie in cookies:
        name = cookie.get("name", "?")
        try:
            driver.add_cookie(cookie)
            added += 1
        except (InvalidCookieDomainException, UnableToSetCookieException) as exc:
            failed += 1
            print(f"[cookies] {name} rejected: {type(exc).__name__}: {exc}")
        except WebDriverException as exc:
            failed += 1
            print(f"[cookies] {name} error: {type(exc).__name__}: {exc}")

    print(f"[cookies] injected {added}, rejected {failed}")
    if not added:
        raise RuntimeError(f"no cookies accepted ({failed} rejected)")

    driver.refresh()
    _wait_ready(driver, INJECT_TIMEOUT)
    return added, failed


def change_password_with_cookies(cookie_raw, new_password, headless=True):
    """Change a password from an exported jar. Returns a result dict; never
    raises for a flow failure, only for infrastructure problems."""
    stamp = time.time()
    raw = parse_cookies(cookie_raw)
    if not raw:
        return {"ok": False, "stage": "parse", "detail": "no cookies parsed from input"}

    cookies = [normalize(c, stamp) for c in raw if c.get("name")]
    email, cid = _identity(cookies)
    print(f"[cookies] parsed={len(raw)} kept={len(cookies)} email={email} cid={bool(cid)}")

    from automation.captcha import download_captcha

    driver = None
    try:
        driver = create_driver(headless=headless)
        try:
            driver.execute_cdp_cmd("Network.enable", {})
            for cookie in cookies:
                params = {"name": cookie["name"], "value": cookie["value"],
                          "path": cookie.get("path", "/"),
                          "secure": bool(cookie.get("secure")),
                          "httpOnly": bool(cookie.get("httpOnly"))}
                if cookie.get("domain"):
                    params["domain"] = cookie["domain"]
                if cookie.get("expiry"):
                    params["expires"] = int(cookie["expiry"])
                try:
                    driver.execute_cdp_cmd("Network.setCookie", params)
                except WebDriverException:
                    pass
        except WebDriverException as exc:
            print(f"[cookies] CDP preset skipped: {type(exc).__name__}")

        added, failed = inject_cookies(driver, cookies, email=email)

        outcome = _settle(driver, email or "")
        print(f"[cookies] settle -> {outcome}")

        if outcome == "net":
            _goto(driver, AUTH_HOST, tries=2, ready=INJECT_TIMEOUT, load_timeout=INJECT_TIMEOUT)
            outcome = _settle(driver, email or "")

        if outcome == "timeout":
            _goto(driver, SUMMARY_URL, tries=2, ready=SUMMARY_LOAD_TIMEOUT,
                  load_timeout=SUMMARY_LOAD_TIMEOUT)
            outcome = _settle(driver, email or "")

        if outcome == "fido":
            return {"ok": False, "stage": "fido",
                    "detail": "stuck on passkey prompt", "injected": added, "rejected": failed}
        if outcome != "form":
            return {"ok": False, "stage": outcome,
                    "detail": "no password form reached", "injected": added, "rejected": failed}

        fields = _wait_fields(driver, 10)
        if len(fields) < 2:
            return {"ok": False, "stage": "form",
                    "detail": f"only {len(fields)} password field(s)", "injected": added}

        captcha_img = download_captcha(driver)
        fields[0].clear()
        fields[0].send_keys(clean_text(new_password))
        time.sleep(0.7)
        fields[1].clear()
        fields[1].send_keys(clean_text(new_password))

        def _has_captcha(drv):
            try:
                return bool(drv.find_elements(By.XPATH, '//img[contains(@src, "GetHIPData")]'))
            except WebDriverException:
                return False

        needs_captcha = _has_captcha(driver)
        print(f"[cookies] captcha={needs_captcha}")

        if needs_captcha:
            return {"ok": True, "stage": "captcha", "driver": driver,
                    "image": captcha_img, "password": new_password, "email": email,
                    "injected": added}

        try:
            fields[1].send_keys(Keys.RETURN)
        except WebDriverException:
            pass
        time.sleep(4)
        if "password has been changed" in driver.page_source.lower():
            return {"ok": True, "stage": "done", "injected": added}
        return {"ok": True, "stage": "submitted", "driver": driver,
                "password": new_password, "captcha": True, "injected": added}

    except Exception as exc:
        print(f"[cookies] failed: {type(exc).__name__}: {exc}")
        traceback.print_exc()
        return {"ok": False, "stage": "error", "detail": f"{type(exc).__name__}: {exc}"}
    finally:
        pass
