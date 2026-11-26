"""
Dhan access token renewal.

Reads DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN from the project .env, calls Dhan's
RenewToken endpoint, and writes the new access token back to .env in place
(only the DHAN_ACCESS_TOKEN line is replaced; every other line is preserved
byte-for-byte).

Importable: eod/eod.py calls renew_token() as step 7, unconditionally.
Manual:     python -m tools.renew_token          (from the repository root)
"""

import logging
import os
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# One level above tools/ — unchanged by the move out of scripts/, which was also
# one level down. It resolves .env and the data/.env.bak backup, so a stray
# `.parent` here points the token write at tools/.env and the engine cold-starts
# tomorrow with an expired token.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_ENV_PATH = _PROJECT_ROOT / ".env"

_DEFAULT_BASE_URL = "https://api.dhan.co/v2"
_TOKEN_KEY = "DHAN_ACCESS_TOKEN"


def _last4(token: str) -> str:
    """Last 4 chars for log diffing without leaking the token."""
    return token[-4:] if token and len(token) >= 4 else "????"


def _write_token_to_env(new_token: str) -> None:
    """
    Replace the DHAN_ACCESS_TOKEN line in .env with the new value.
    Preserves every other line verbatim.

    Rewrites in place (open r+, truncate, write, fsync) so the write
    succeeds whether .env is a regular host file or a single-file Docker
    bind mount — the latter rejects atomic-rename patterns with EBUSY/EXDEV.
    A pre-write backup is dropped at data/.env.bak (bind-mounted, host-visible)
    and a read-back verification restores the original on any mismatch.
    """
    if not _ENV_PATH.exists():
        raise FileNotFoundError(f".env not found at {_ENV_PATH}")

    with _ENV_PATH.open("r", encoding="utf-8") as f:
        original = f.read()

    backup_path = _PROJECT_ROOT / "data" / ".env.bak"
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path.write_text(original, encoding="utf-8")

    lines = original.splitlines(keepends=True)
    new_line = f"{_TOKEN_KEY}={new_token}\n"
    replaced = False
    for i, line in enumerate(lines):
        if line.lstrip().startswith(f"{_TOKEN_KEY}="):
            lines[i] = new_line
            replaced = True
            break

    if not replaced:
        logger.warning(f"{_TOKEN_KEY} line not found in .env; appending")
        if lines and not lines[-1].endswith("\n"):
            lines[-1] = lines[-1] + "\n"
        lines.append(new_line)

    new_contents = "".join(lines)

    with _ENV_PATH.open("r+", encoding="utf-8") as f:
        f.seek(0)
        f.truncate()
        f.write(new_contents)
        f.flush()
        os.fsync(f.fileno())

    with _ENV_PATH.open("r", encoding="utf-8") as f:
        readback = f.read()

    if new_token not in readback:
        with _ENV_PATH.open("r+", encoding="utf-8") as f:
            f.seek(0)
            f.truncate()
            f.write(original)
            f.flush()
            os.fsync(f.fileno())
        raise RuntimeError(
            f"Token writeback verification failed; restored original .env "
            f"(backup also at {backup_path})"
        )


def renew_token() -> Optional[str]:
    """
    Renew the Dhan access token and persist to .env.

    Returns the new token on success, None on failure.
    Never raises — failures are logged so the EOD pipeline can continue.
    """
    if not _ENV_PATH.exists():
        logger.error(f"renew_token: .env not found at {_ENV_PATH} — file missing or bind mount broken")
        return None

    load_dotenv(dotenv_path=_ENV_PATH, override=True)

    client_id = os.getenv("DHAN_CLIENT_ID")
    access_token = os.getenv("DHAN_ACCESS_TOKEN")
    base_url = os.getenv("DHAN_BASE_URL", _DEFAULT_BASE_URL).rstrip("/")

    if not client_id or not access_token:
        logger.error("renew_token: missing DHAN_CLIENT_ID or DHAN_ACCESS_TOKEN in .env")
        return None

    url = f"{base_url}/RenewToken"
    headers = {
        "access-token": access_token.strip(),
        "dhanClientId": str(client_id).strip(),
    }

    try:
        response = requests.get(url, headers=headers, timeout=30)
    except requests.RequestException as e:
        logger.error(f"renew_token: HTTP request failed: {e}")
        return None

    if response.status_code != 200:
        logger.error(
            f"renew_token: non-200 from Dhan ({response.status_code}): "
            f"{response.text[:300]}"
        )
        return None

    try:
        data = response.json()
    except ValueError as e:
        logger.error(f"renew_token: response was not JSON: {e}")
        return None

    new_token = data.get("token") or data.get("accessToken")
    if not new_token:
        logger.error(f"renew_token: response missing 'token'/'accessToken': {data}")
        return None

    try:
        _write_token_to_env(new_token)
    except Exception as e:
        logger.error(f"renew_token: token renewed but .env writeback failed: {e}")
        return None

    logger.info(
        f"renew_token: token rotated (...{_last4(access_token)} -> ...{_last4(new_token)})"
    )
    return new_token


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    result = renew_token()
    if result is None:
        raise SystemExit(1)
