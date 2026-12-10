from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
import os
import platform

CHROME_CANDIDATES = [
    os.environ.get("CHROME_BIN") or "",
    "/usr/local/bin/google-chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/opt/chrome/chrome-linux64/chrome",
    "/usr/bin/chromium-browser",
    "/usr/bin/chromium",
]

DRIVER_CANDIDATES = [
    os.environ.get("CHROMEDRIVER_PATH") or "",
    "/usr/local/bin/chromedriver",
    "/opt/chromedriver/chromedriver-linux64/chromedriver",
    "/usr/bin/chromedriver",
    "/usr/lib/chromium/chromedriver",
]


def _first_existing(candidates):
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def create_driver(headless=False):

    options = Options()
    # "eager" returns on DOMContentLoaded; the Microsoft pages are SPAs whose
    # forms are not in the DOM yet, so a bridge/proof page gets counted as loaded
    options.page_load_strategy = "normal"

    options.add_argument("--headless=new")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-setuid-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-webauthn")
    options.add_argument("--disable-background-networking")
    options.add_argument("--disable-component-update")
    options.add_argument("--disable-default-apps")
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-sync")
    options.add_argument("--disable-dns-prefetch")
    options.add_argument("--dns-prefetch-disable")
    options.add_argument("--mute-audio")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--password-store=basic")

    # login.microsoft.com (fido bridge) and account.microsoft.com (profile) are
    # the two hosts that time out on some egress paths. Pin them if needed, e.g.
    #   HOST_RESOLVER_RULES="MAP login.microsoft.com 20.190.151.7, MAP account.microsoft.com 20.190.151.7"
    resolver = os.environ.get("HOST_RESOLVER_RULES")
    if resolver:
        options.add_argument(f"--host-resolver-rules={resolver}")

    webauthn_features = [
        "WebAuthentication",
        "WebAuthn",
        "WebAuthenticationAPI",
        "WebAuthenticationSecurityKey",
        "WebAuthenticationUI",
    ]

    if platform.system().lower() == "windows":
        webauthn_features.extend([
            "WindowsHello",
            "WindowsHelloForSecurityKeys",
            "WebAuthenticationWindowsHello",
        ])
        options.add_argument("--disable-webauthn-uvpa")

    options.add_argument(f"--disable-features={','.join(webauthn_features)}")

    prefs = {
        "credentials_enable_autosignin": False,
        "credentials_enable_service": False,
        "webauthn.enable_win_native_api": False,
        "webauthn.enable_usb": False,
        "webauthn.enable_platform_authenticators": False,
        "webauthn.virtual_authenticators_enabled": False,
    }
    options.add_experimental_option("prefs", prefs)

    if platform.system().lower() == "linux":
        user_agent = (
            "Mozilla/5.0 (X11; Linux x86_64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/137.0.0.0 Safari/537.36"
        )
    else:
        user_agent = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/137.0.0.0 Safari/537.36"
        )

    options.add_argument(f"user-agent={user_agent}")

    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)

    chrome_bin = _first_existing(CHROME_CANDIDATES)
    driver_bin = _first_existing(DRIVER_CANDIDATES)

    print(f"[driver] chrome={chrome_bin}")
    print(f"[driver] chromedriver={driver_bin}")

    if chrome_bin:
        options.binary_location = chrome_bin

    if not driver_bin:
        raise RuntimeError(
            "chromedriver not found. Looked in: " + ", ".join(p for p in DRIVER_CANDIDATES if p)
        )

    driver = webdriver.Chrome(
        service=Service(executable_path=driver_bin),
        options=options,
    )
    print("[driver] started")

    driver.set_page_load_timeout(45)
    driver.set_script_timeout(30)

    try:
        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": """
Object.defineProperty(navigator, 'webdriver', {
    get: () => undefined
});
window.navigator.chrome = { runtime: {} };
Object.defineProperty(navigator, 'plugins', { get: () => [1,2,3] });
Object.defineProperty(navigator, 'languages', { get: () => ['en-US','en'] });
"""
            },
        )
    except Exception as e:
        print(f"[driver] anti-detection failed: {e}")

    return driver
