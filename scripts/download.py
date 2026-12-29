"""Download the MagnaCare PPO In-Network machine-readable file.

The default URL is the stable public MagnaCare Transparency portal page:
https://clm.magnacare.com/transparency

That page links to the current "MagnaCare In Network File" (a ZIP file) via
its quick-links endpoint, whose download URL is a short-lived signed blob
URL. When a MagnaCare portal URL is supplied, this script locates the
MagnaCare PPO file and requests a fresh signed URL automatically. Direct
file URLs (including .json, .json.gz, .zip) are also supported via --url or
MRF_URL.

The download is streamed in chunks to <output>.part and renamed only when
complete. GZIP and ZIP sources are decompressed by streaming.

Usage:
    python scripts/download.py [--url URL] [--output PATH] [--force]
"""

from __future__ import annotations

import argparse
import gzip
import html
import os
import re
import shutil
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_URL = "https://clm.magnacare.com/transparency"
DEFAULT_OUTPUT = PROJECT_ROOT / "data" / "raw" / "MagnaCarePPO_In-Network.json"
CHUNK_SIZE = 1024 * 1024  # 1 MiB
USER_AGENT = "magnacare-in-network-data-extractor/1.0"


def redact_url(url: str) -> str:
    """Hide query strings (signed tokens) when printing a URL."""
    parsed = urlparse(url)
    if parsed.query:
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}?<redacted>"
    return url


def looks_like_html(first_chunk: bytes) -> bool:
    head = first_chunk[:2048].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return (
        head.startswith(b"<!doctype html")
        or head.startswith(b"<html")
        or head.startswith(b"<head")
        or head.startswith(b"<body")
        or (b"<html" in head[:1024])
    )


def parse_anchor_attributes(page_html: str) -> list[dict[str, str]]:
    anchors = []
    for tag in re.findall(r"<a\b[^>]*>", page_html, flags=re.IGNORECASE):
        attrs = {}
        for name, value in re.findall(
            r'([a-zA-Z0-9_-]+)\s*=\s*"([^"]*)"', tag
        ):
            attrs[name.lower()] = html.unescape(value)
        anchors.append(attrs)
    return anchors


def resolve_magnacare_portal(url: str, session: requests.Session) -> str:
    """Resolve the MagnaCare portal page to a fresh signed file URL."""
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    quick_links_url = f"{base}/Transparency/magnacare/quick-links"

    print(f"Resolving MagnaCare download link from {quick_links_url} ...")
    try:
        response = session.get(quick_links_url, timeout=(30, 60))
        response.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(
            f"Could not load MagnaCare quick links: {exc}"
        ) from exc

    anchors = parse_anchor_attributes(response.text)
    match = None
    for attrs in anchors:
        network = attrs.get("data-network", "").strip().lower()
        filename = attrs.get("data-fname", "").strip().lower()
        if network == "magnacare ppo" and "magnacareppo_in-network" in filename:
            match = attrs
            break
    if match is None:
        for attrs in anchors:
            filename = attrs.get("data-fname", "").strip().lower()
            if "magnacareppo_in-network" in filename:
                match = attrs
                break
    if match is None:
        raise RuntimeError(
            "Could not locate the MagnaCare PPO In-Network file on the "
            "MagnaCare Transparency portal. Open the portal in a browser, "
            "click the MagnaCare In Network File link, or pass the direct "
            "file URL with --url / MRF_URL."
        )

    filename = match.get("data-fname", "MagnaCarePPO_In-Network file")
    external_href = match.get("data-href", "").strip()
    if external_href.startswith(("http://", "https://")):
        print(f"Found {filename}; using external link from portal.")
        return external_href

    run_history_id = match.get("data-rhid", "").strip()
    if not run_history_id or run_history_id == "0":
        raise RuntimeError(
            f"Portal entry for {filename} has no runHistoryID to download."
        )

    # The portal itself calls https://ipinfo.io to obtain the client IP.
    ip_address = "127.0.0.1"
    try:
        ip_response = session.get("https://ipinfo.io/json", timeout=(10, 20))
        if ip_response.ok:
            ip_address = ip_response.json().get("ip") or ip_address
    except (requests.RequestException, ValueError):
        pass

    download_api = f"{base}/Transparency/magnacare/download-file"
    try:
        api_response = session.get(
            download_api,
            params={"runHistoryID": run_history_id, "ipAddress": ip_address},
            timeout=(30, 60),
        )
        api_response.raise_for_status()
        payload = api_response.json()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(
            f"Could not obtain download URL for {filename}: {exc}"
        ) from exc

    data_url = payload.get("Data") if isinstance(payload, dict) else None
    if not isinstance(data_url, str) or not data_url.startswith(
        ("http://", "https://")
    ):
        raise RuntimeError(
            f"Portal did not return a valid download URL for {filename}: "
            f"{payload}"
        )
    print(f"Found {filename} (runHistoryID={run_history_id}).")
    return data_url


def is_magnacare_portal(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    return (
        host == "clm.magnacare.com"
        and ("transparency" in path or "quick-links" in path)
    )


def detect_compression(part_path: Path) -> str:
    with open(part_path, "rb") as handle:
        magic = handle.read(4)
    if magic.startswith(b"\x1f\x8b"):
        return "gz"
    if magic.startswith(b"PK\x03\x04") or magic.startswith(b"PK\x05\x06"):
        return "zip"
    return "none"


def extract_gzip_stream(source: Path, destination: Path) -> None:
    with gzip.open(source, "rb") as src, open(destination, "wb") as dst:
        shutil.copyfileobj(src, dst, length=CHUNK_SIZE)


def extract_zip_stream(source: Path, destination: Path) -> str:
    with zipfile.ZipFile(source) as archive:
        members = [info for info in archive.infolist() if not info.is_dir()]
        if not members:
            raise RuntimeError("ZIP archive contains no files.")
        chosen = None
        json_members = [
            info for info in members if info.filename.lower().endswith(".json")
        ]
        if len(json_members) == 1:
            chosen = json_members[0]
        elif len(members) == 1:
            chosen = members[0]
        else:
            names = ", ".join(info.filename for info in members[:10])
            raise RuntimeError(
                f"ZIP archive has multiple files and no single JSON member: {names}"
            )
        with archive.open(chosen) as src, open(destination, "wb") as dst:
            shutil.copyfileobj(src, dst, length=CHUNK_SIZE)
        return chosen.filename


def download_file(url: str, output: Path, force: bool) -> None:
    if output.exists() and not force:
        print(
            f"Skipping download: {output} already exists "
            "(use --force to overwrite)."
        )
        return

    output.parent.mkdir(parents=True, exist_ok=True)
    part_path = output.with_name(output.name + ".part")
    extract_part = output.with_name(output.name + ".extract.part")

    for temp_path in (part_path, extract_part):
        if temp_path.exists():
            temp_path.unlink()

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    download_url = url
    if is_magnacare_portal(url):
        download_url = resolve_magnacare_portal(url, session)

    print(f"Downloading {redact_url(download_url)}")
    started = time.perf_counter()
    try:
        with session.get(
            download_url,
            stream=True,
            timeout=(30, 120),
            allow_redirects=True,
        ) as response:
            if response.status_code >= 400:
                raise RuntimeError(
                    f"HTTP {response.status_code} {response.reason} while "
                    f"downloading {redact_url(download_url)}"
                )
            content_type = response.headers.get("Content-Type", "").lower()
            if "text/html" in content_type or "application/xhtml" in content_type:
                raise RuntimeError(
                    "Response is an HTML page, not the data file "
                    f"(Content-Type: {content_type}). Check the URL."
                )

            downloaded = 0
            first_chunk = True
            with open(part_path, "wb") as handle:
                for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                    if not chunk:
                        continue
                    if first_chunk:
                        if looks_like_html(chunk):
                            raise RuntimeError(
                                "Response is an HTML page, not the data file. "
                                "Check the URL or use the direct MRF URL."
                            )
                        first_chunk = False
                    handle.write(chunk)
                    downloaded += len(chunk)

            if downloaded == 0:
                raise RuntimeError("Downloaded file is empty.")

        compression = detect_compression(part_path)
        if compression == "zip":
            print(
                f"Downloaded {downloaded:,} bytes; extracting ZIP by streaming ..."
            )
            member = extract_zip_stream(part_path, extract_part)
            os.replace(extract_part, output)
            part_path.unlink(missing_ok=True)
            print(f"Extracted {member} -> {output}")
        elif compression == "gz":
            print(
                f"Downloaded {downloaded:,} bytes; decompressing GZIP by streaming ..."
            )
            extract_gzip_stream(part_path, extract_part)
            os.replace(extract_part, output)
            part_path.unlink(missing_ok=True)
            print(f"Decompressed GZIP -> {output}")
        else:
            os.replace(part_path, output)
    except Exception:
        for temp_path in (part_path, extract_part):
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    elapsed = time.perf_counter() - started
    final_size = output.stat().st_size
    print(
        f"Saved {output} ({final_size:,} bytes, "
        f"{final_size / (1024 ** 2):.2f} MB) in {elapsed:.1f}s"
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download the MagnaCare PPO In-Network MRF JSON file."
    )
    parser.add_argument(
        "--url",
        default=None,
        help=(
            "Source URL (portal page or direct .json/.gz/.zip URL). "
            "Defaults to MRF_URL environment variable, then the stable "
            "MagnaCare Transparency portal page."
        ),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"Output JSON path (default: {DEFAULT_OUTPUT})",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite the output file if it already exists.",
    )
    args = parser.parse_args()

    env_url = os.environ.get("MRF_URL", "").strip()
    url = (args.url or "").strip() or env_url or DEFAULT_URL

    try:
        download_file(url, args.output, args.force)
    except Exception as exc:  # report a clear one-line failure
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
