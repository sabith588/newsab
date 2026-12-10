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
SUMMARY_URL = "https://account.live.com/summarypage.aspx"
PROFILE_URL = "https://account.microsoft.com/profile"
LOGIN_URL = "https://login.live.com/"

# account.microsoft.com is unreachable from GitHub runners (h1 times out, h2
# resets), so it is a last resort behind USE_MS_PROFILE=1. The summary page on
# account.live.com carries the same name field and that host works.
PROFILE_LOAD_TIMEOUT = 12
SUMMARY_LOAD_TIMEOUT = 20
MAIN_LOAD_TIMEOUT = 45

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
    try:
        source = driver.page_source.lower()
    except WebDriverException:
        return False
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
                time.sleep(1)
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
        except WebDriverException:
            source = ""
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


def _texts(driver):
    out = []
    try:
        for span in driver.find_elements(By.CSS_SELECTOR, "span.fui-Text, span, div"):
            text = (span.text or "").strip()
            if text and len(text) < 60:
                out.append(text)
    except WebDriverException:
        pass
    return out


def _summary(driver):
    """Name/DOB/region from account.live.com/summarypage.aspx."""
    info = {"name": None, "dob": None, "region": None}
    for selector in NAME_SELECTORS:
        try:
            element = driver.find_element(By.CSS_SELECTOR, selector)
            text = (element.text or "").strip()
            if text:
                info["name"] = text
                break
        except WebDriverException:
            continue
    if not info["name"]:
        _, title = _page(driver)
        for sep in (" - ", " | "):
            if sep in title:
                candidate = title.split(sep)[-1].strip()
                if candidate and "microsoft" not in candidate.lower():
                    info["name"] = candidate
                    break
    for text in _texts(driver):
        if not info["dob"] and "/" in text and len(text.split("/")) == 3:
            info["dob"] = text.split(";")[0].strip()
        elif not info["region"] and text in COUNTRIES:
            info["region"] = text
        if info["dob"] and info["region"]:
            break
    return info


def _profile(driver):
    info = {"name": None, "dob": None, "region": None}
    try:
        info["name"] = driver.find_element(
            By.ID, "profile.profile-page.personal-section.full-name"
        ).text.strip()
    except WebDriverException:
        pass
    for text in _texts(driver):
        if not info["dob"] and "/" in text and len(text.split("/")) == 3:
            info["dob"] = text.split(";")[0].strip()
        elif not info["region"] and text in COUNTRIES:
            info["region"] = text
        if info["dob"] and info["region"]:
            break
    return info


def _scrape_info(driver, info, state):
    """Best effort name/dob/region. Never fatal, never retried once dead."""
    if info.get("name"):
        return
    if not state.get("summary_dead"):
        if _goto(driver, SUMMARY_URL, tries=1, ready=10, load_timeout=SUMMARY_LOAD_TIMEOUT):
            _settle(driver, info["email"], timeout=6)
            info.update(_summary(driver))
        else:
            print("[cookies] summary page unreachable")
            state["summary_dead"] = True
    if info.get("name"):
        return
    if os.environ.get("USE_MS_PROFILE") == "1" and not state.get("profile_dead"):
        if _goto(driver, PROFILE_URL, tries=1, ready=8, load_timeout=PROFILE_LOAD_TIMEOUT):
            _settle(driver, info["email"], timeout=6)
            info.update(_profile(driver))
        else:
            print("[cookies] profile page unreachable")
            state["profile_dead"] = True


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
    url, title = _page(driver)
    print(f"[cookies] stuck on {url!r} title={title!r} fido={_is_fido(driver)} "
          f"net={_is_net_error(driver)}")
    return _screenshot(driver, uid)


def _on_change_page(driver):
    url, _ = _page(driver)
    return "password/change" in url.lower()


def _on_signin_page(driver):
    url, _ = _page(driver)
    return "login.srf" in url.lower()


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

        _goto(driver, LOGIN_URL, tries=1, ready=10)
        time.sleep(2)

        info = {"email": email, "cid": cid}
        state = {}
        fields = []
        saw_fido = False
        saw_net = False
        change_ok_seen = False

        for attempt in range(3):
            _goto(driver, PROOFS_URL, tries=1, ready=12)
            _settle(driver, email, timeout=10)
            if _is_fido(driver):
                saw_fido = True
                _escape_fido(driver)

            loaded = _goto(driver, CHANGE_URL, tries=2, ready=20)
            change_ok = loaded and not _is_net_error(driver)
            if change_ok:
                change_ok_seen = True
            else:
                saw_net = True
                _diag(driver, uid)

            st = _settle(driver, email) if change_ok else "net"
            if st == "fido":
                saw_fido = True
            if st == "net":
                saw_net = True
            fields = _wait_fields(driver, 8) if change_ok else []
            print(f"[cookies] attempt {attempt + 1}/3 change_ok={change_ok} "
                  f"state={st} fields={len(fields)}")
            if fields or st == "done":
                break

            if _on_signin_page(driver) and _visible_password_fields(driver):
                return {"error": "current_password_required",
                        "screenshot": _diag(driver, uid), **info}

            if _on_change_page(driver):
                time.sleep(3)
                fields = _wait_fields(driver, 8)
                if fields:
                    break

            _diag(driver, uid)
            _scrape_info(driver, info, state)
            if info.get("name"):
                print(f"[cookies] session alive ({info['name']}), retrying")
            time.sleep(2)

            if change_ok:
                _goto(driver, CHANGE_URL, tries=1, ready=15)

        if not fields:
            shot = _diag(driver, uid)
            _scrape_info(driver, info, state)
            # the change page rendering at all proves the session is alive,
            # regardless of whether the info page cooperates
            if change_ok_seen:
                return {"error": "form_not_found", "screenshot": shot, **info}
            if saw_net or _is_net_error(driver):
                return {"error": "network", "screenshot": shot, **info}
            if saw_fido or _is_fido(driver):
                return {"error": "fido_bridge", "screenshot": shot, **info}
            return {"error": "session_invalid", "screenshot": shot, **info}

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
