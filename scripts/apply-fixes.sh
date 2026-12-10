#!/usr/bin/env bash
set -euo pipefail

cat > automation/captcha.py <<'PYEOF'
import base64
import time
from io import BytesIO
from urllib.parse import urljoin

import requests
from PIL import Image
from selenium.webdriver.common.by import By

TIMEOUT = 20


def _element(driver):
    return driver.find_element(By.XPATH, '//img[contains(@src, "GetHIPData")]')


def _buf(raw):
    img = Image.open(BytesIO(raw))
    buf = BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def _session(driver, referer):
    s = requests.Session()
    s.headers.update({
        "User-Agent": driver.execute_script("return navigator.userAgent"),
        "Referer": referer,
        "Accept": "image/avif,image/webp,image/png,image/*,*/*;q=0.8",
    })
    for c in driver.get_cookies():
        try:
            s.cookies.set(c["name"], c["value"], domain=c.get("domain"))
        except Exception:
            pass
    return s


def download_captcha(driver, retries=2):
    last = "unknown"
    for _ in range(retries + 1):
        try:
            element = _element(driver)
            src = element.get_attribute("src") or ""
            referer = driver.current_url
            if src.startswith("data:image"):
                return _buf(base64.b64decode(src.split(",", 1)[1]))
            resp = _session(driver, referer).get(urljoin(referer, src), timeout=TIMEOUT)
            if resp.ok and resp.content:
                print("CAPTCHA downloaded.")
                return _buf(resp.content)
            last = f"HTTP {resp.status_code}"
        except Exception as exc:
            last = repr(exc)
        try:
            print("CAPTCHA: falling back to element screenshot.")
            return _buf(_element(driver).screenshot_as_png)
        except Exception as exc:
            last = f"{last} / screenshot {exc}"
        time.sleep(1)
    print(f"CAPTCHA download failed: {last}")
    return None
PYEOF

cat > automation/reset_password.py <<'PYEOF'
import time

from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

from automation.driver import create_driver

ERROR_MARKERS = (
    "isn't correct", "is not correct", "doesn't meet", "must be at least",
    "try another password", "can't use", "password requirements", "didn't work",
)
SUCCESS_MARKERS = (
    "password changed", "password has been changed", "your password was changed",
    "you're all set", "all set",
)


def clean_text(text):
    return "".join(c for c in str(text or "") if ord(c) <= 0xFFFF)


def _verdict(driver, timeout=25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            source = driver.page_source.lower()
        except Exception:
            source = ""
        if any(m in source for m in SUCCESS_MARKERS):
            return True
        if any(m in source for m in ERROR_MARKERS):
            return False
        try:
            if not driver.find_elements(By.ID, "iPassword"):
                return True
        except Exception:
            pass
        time.sleep(1)
    return None


def _fill(driver, element_id, value):
    field = WebDriverWait(driver, 20).until(
        EC.presence_of_element_located((By.ID, element_id))
    )
    field.clear()
    field.send_keys(clean_text(value))
    return field


def perform_password_reset(resetlink, email, new_password, old_password=None):
    print("Starting password reset flow...")
    driver = create_driver()
    try:
        try:
            driver.get(resetlink)
        except Exception:
            try:
                driver.execute_script("window.stop()")
            except Exception:
                pass

        _fill(driver, "AccountNameInput", email).send_keys(Keys.RETURN)
        WebDriverWait(driver, 20).until(EC.presence_of_element_located((By.ID, "iPassword")))

        old = driver.find_elements(By.CSS_SELECTOR, 'input[data-nuid="PreviousPasswordInput"]')
        if old and old_password:
            old[0].clear()
            old[0].send_keys(clean_text(old_password))

        _fill(driver, "iPassword", new_password)
        retype = _fill(driver, "iRetypePassword", new_password)
        time.sleep(1)
        retype.send_keys(Keys.RETURN)

        verdict = _verdict(driver)
        if verdict is True:
            print("Reset confirmed.")
            return {"ok": True, "password": new_password}
        if verdict is False:
            print("New password rejected.")
            return {"ok": False, "error": "rejected"}
        return {"ok": False, "error": "unverified"}
    except Exception as exc:
        print(f"Reset failed: {exc}")
        return {"ok": False, "error": str(exc)[:200]}
    finally:
        try:
            driver.quit()
        except Exception:
            pass
PYEOF

sed -i -E 's/requests\.(get|post)\((.*)\)$/requests.\1(\2, timeout=20)/' tempmail.py

python3 scripts/patch_main.py

python3 -m py_compile main.py tempmail.py automation/captcha.py automation/reset_password.py
echo "fixes applied"
