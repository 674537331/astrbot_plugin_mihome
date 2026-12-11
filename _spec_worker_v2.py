"""Isolated public MIoT v2 spec fetch worker.

The caller must impose an independent wall-clock subprocess deadline.
This worker never loads account credentials or follows redirects.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx

if __name__ == "__main__" and sys.flags.safe_path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from _auth_storage import is_link_or_reparse_point  # noqa: E402
from _miot_spec_v2 import SPEC_URL, cache_filename, normalize_spec, validate_spec, validate_urn  # noqa: E402

MAX_SPEC_BYTES = 4 * 1024 * 1024
SPEC_FETCH_TIMEOUT = 15.0


def fetch_spec(urn: str, *, client: httpx.Client | None = None) -> dict:
    urn = validate_urn(urn)
    if client is None:
        with httpx.Client(
            follow_redirects=False, timeout=SPEC_FETCH_TIMEOUT,
            headers={"User-Agent": "astrbot-mihome/miot-v2"},
        ) as owned:
            return fetch_spec(urn, client=owned)
    with client.stream("GET", SPEC_URL, params={"type": urn}, follow_redirects=False) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            if len(body) + len(chunk) > MAX_SPEC_BYTES:
                raise ValueError("Specification response exceeds size limit")
            body.extend(chunk)
    return normalize_spec(urn, json.loads(body))


def write_spec(urn: str, directory: Path, spec: dict) -> Path:
    """Write only into caller-owned temporary directory; never overwrite."""
    urn = validate_urn(urn)
    if is_link_or_reparse_point(directory) or not directory.is_dir():
        raise ValueError("Invalid temporary cache directory")
    validate_spec(spec, urn)
    target = directory / cache_filename(urn)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(spec, file, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            file.flush()
            os.fsync(file.fileno())
        target.chmod(0o600)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target


def main() -> int:
    if len(sys.argv) != 3:
        print("ERROR: invalid argument count", flush=True)
        return 2
    try:
        urn = validate_urn(sys.argv[1])
        directory = Path(sys.argv[2])
        if is_link_or_reparse_point(directory) or not directory.is_dir():
            raise ValueError("Invalid temporary cache directory")
        write_spec(urn, directory, fetch_spec(urn))
    except Exception as exc:
        # Do not print network response, URL parameters or local paths.
        print(f"ERROR: specification fetch failed ({type(exc).__name__})", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
