"""
Angel One credentials from .env (project folder) or the environment.
"""
import os

import pyotp

from algo import PROJECT_DIR

REQUIRED_ENV = ("ANGEL_API_KEY", "ANGEL_CLIENT_ID", "ANGEL_PIN", "ANGEL_TOTP_SECRET")
ENV_FILE = os.path.join(PROJECT_DIR, ".env")


def load_env_file(path=ENV_FILE):
    """Read KEY=value lines from .env. A filled-in .env value wins over the same variable
    set in the PowerShell window (avoids stale $env: placeholders)."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if v:
                os.environ[k] = v


def check_credentials():
    """Load .env and stop with a clear message if a credential is missing or malformed."""
    load_env_file()
    missing = [n for n in REQUIRED_ENV if not os.environ.get(n)]
    if missing:
        raise SystemExit("Missing credentials: " + ", ".join(missing) + "\n"
                         f"Copy .env.example to {ENV_FILE}, fill in your values after the = signs, "
                         "save, run again.")
    placeholders = [n for n in REQUIRED_ENV
                    if os.environ[n].strip().lower().startswith(("your_", "paste_"))]
    if placeholders:
        raise SystemExit("Still the example placeholder text: " + ", ".join(placeholders))
    os.environ["ANGEL_TOTP_SECRET"] = os.environ["ANGEL_TOTP_SECRET"].replace(" ", "").strip()
    try:
        pyotp.TOTP(os.environ["ANGEL_TOTP_SECRET"]).now()
    except Exception:
        raise SystemExit("ANGEL_TOTP_SECRET is not a valid TOTP key. Use the TEXT key shown at "
                         "smartapi.angelone.in/enable-totp (letters A-Z and digits 2-7).")
