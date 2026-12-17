"""Download a large public file once: streamed, resumable, size- and sha256-checked.

Anonymous Hugging Face downloads are rate limited per request, so a file is fetched
in one request (resumed with a Range header after a drop), never column by column.
HF_TOKEN, if set, is sent as a bearer token and lifts the anonymous limits.
"""
from __future__ import annotations

import hashlib
import os
import sys
import time
from pathlib import Path

import httpx


class DownloadError(RuntimeError):
    pass


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fetch(url: str, dest: Path, size: int | None = None, sha256: str | None = None,
          progress: bool = True, retries: int = 5) -> Path:
    """dest when it exists and checks out; otherwise download it (resuming a .part file)."""
    dest = Path(dest)
    if dest.exists() and (size is None or dest.stat().st_size == size):
        if sha256 is None or _sha256(dest) == sha256:
            return dest
        dest.unlink()  # corrupt: fetch again
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    headers = {"User-Agent": "agentact-dataset-loader"}
    if os.environ.get("HF_TOKEN") and "huggingface.co" in url:
        headers["Authorization"] = f"Bearer {os.environ['HF_TOKEN']}"
    last = 0.0
    for attempt in range(retries):
        have = part.stat().st_size if part.exists() else 0
        if size is not None and have >= size:
            break
        h = {**headers, **({"Range": f"bytes={have}-"} if have else {})}
        try:
            with httpx.stream("GET", url, headers=h, follow_redirects=True, timeout=60) as r:
                if r.status_code == 429:
                    wait = int(r.headers.get("retry-after", "60"))
                    raise DownloadError(f"rate limited by the host; retry in {wait}s (or set HF_TOKEN)")
                if r.status_code not in (200, 206):
                    raise DownloadError(f"HTTP {r.status_code} for {url}")
                mode = "ab" if (have and r.status_code == 206) else "wb"
                done = have if mode == "ab" else 0
                total = size or (done + int(r.headers.get("content-length", 0)) or None)
                with open(part, mode) as f:
                    for chunk in r.iter_bytes(1 << 20):
                        f.write(chunk)
                        done += len(chunk)
                        if progress and time.monotonic() - last > 2:
                            last = time.monotonic()
                            pct = f" {100 * done / total:.0f}%" if total else ""
                            print(f"  downloading {dest.name}: {done / 1e6:.0f} MB{pct}", file=sys.stderr, flush=True)
            break
        except (httpx.HTTPError, DownloadError) as exc:
            if isinstance(exc, DownloadError) and "rate limited" in str(exc) or attempt == retries - 1:
                raise DownloadError(str(exc)) from exc
            time.sleep(2 ** attempt)
    if size is not None and part.stat().st_size != size:
        raise DownloadError(f"{dest.name}: got {part.stat().st_size} bytes, expected {size}")
    if sha256 is not None:
        got = _sha256(part)
        if got != sha256:
            part.unlink()
            raise DownloadError(f"{dest.name}: sha256 {got} does not match {sha256}")
    part.replace(dest)
    return dest
