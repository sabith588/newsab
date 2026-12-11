"""Grab the HIP captcha. Screenshot, not re-fetch: the src URL is session
bound, so a fresh requests.get can return a different challenge than the
one the form is validating against."""

from io import BytesIO

from PIL import Image
from selenium.webdriver.common.by import By

SELECTORS = (
    '//img[contains(@src, "GetHIPData")]',
    '//img[contains(@id, "hip")]',
    '//img[contains(@class, "hip")]',
    '//img[contains(@alt, "captcha")]',
    '//img[contains(@src, "captcha")]',
)


def _find(driver):
    for selector in SELECTORS:
        try:
            for element in driver.find_elements(By.XPATH, selector):
                if element.is_displayed() and element.size.get("width", 0) > 20:
                    return element
        except Exception:
            continue
    return None


def download_captcha(driver):
    """Return a PNG BytesIO of the on-page captcha, or None."""
    if hasattr(driver, "save_screenshot"):
        element = _find(driver)
        if element is not None:
            try:
                # scroll into view; a clipped shot breaks the solver
                driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center'});", element
                )
                png = element.screenshot_as_png
                img = Image.open(BytesIO(png)).convert("RGB")
                w, h = img.size
                if w >= 20 and h >= 10:
                    img = img.resize((w * 2, h * 2), Image.LANCZOS)
                buf = BytesIO()
                img.save(buf, format="PNG")
                buf.seek(0)
                print(f"[captcha] captured {w}x{h} from page")
                return buf
            except Exception as e:
                print(f"[captcha] element screenshot failed: {type(e).__name__}: {e}")
        else:
            print("[captcha] captcha element not found on page")

    # fallback: full page, full size
    try:
        png = driver.get_screenshot_as_png()
        img = Image.open(BytesIO(png)).convert("RGB")
        buf = BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        print("[captcha] fallback full-page screenshot")
        return buf
    except Exception as e:
        print(f"[captcha] page screenshot failed: {type(e).__name__}: {e}")
        return None
