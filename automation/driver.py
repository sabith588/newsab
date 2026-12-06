from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
import os
import platform


def create_driver(headless=False):

    options = Options()

    if headless:
        options.add_argument("--headless=new")
    else:
        options.add_argument("--start-minimized")

    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--incognito")

    # Disable WebAuthn / Security Key prompts
    options.add_argument("--disable-webauthn")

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

    options.add_argument(
        f"--disable-features={','.join(webauthn_features)}"
    )

    prefs = {
        "credentials_enable_autosignin": False,
        "credentials_enable_service": False,
        "webauthn.enable_win_native_api": False,
        "webauthn.enable_usb": False,
        "webauthn.enable_platform_authenticators": False,
        "webauthn.virtual_authenticators_enabled": False,
    }

    options.add_experimental_option("prefs", prefs)

    system = platform.system().lower()

    if system == "linux":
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

    options.add_experimental_option(
        "excludeSwitches",
        ["enable-automation"]
    )
    options.add_experimental_option(
        "useAutomationExtension",
        False
    )

    # Render Chrome locations
    chrome_paths = [
        "/usr/local/bin/google-chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium-browser",
        "/usr/bin/chromium",
    ]

    for chrome_path in chrome_paths:
        if os.path.exists(chrome_path):
            options.binary_location = chrome_path
            print(f"✅ Chrome found: {chrome_path}")
            break

    try:
        # Render provides chromedriver
        driver = webdriver.Chrome(
            service=Service("/usr/local/bin/chromedriver"),
            options=options
        )

        print("✅ ChromeDriver initialized successfully")

    except Exception as e:
        print(f"❌ ChromeDriver initialization failed: {e}")

        # Fallback to Selenium Manager
        driver = webdriver.Chrome(options=options)

        print("✅ Selenium Manager fallback successful")

    try:
        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": """
Object.defineProperty(navigator, 'webdriver', {
    get: () => undefined
});

window.navigator.chrome = {
    runtime: {}
};

Object.defineProperty(navigator, 'plugins', {
    get: () => [1,2,3]
});

Object.defineProperty(navigator, 'languages', {
    get: () => ['en-US','en']
});
"""
            },
        )
    except Exception as e:
        print(f"⚠️ Anti-detection setup failed: {e}")

    return driver