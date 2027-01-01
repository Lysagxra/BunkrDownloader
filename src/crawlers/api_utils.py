"""Utilities for resolving and signing downloadable media URLs from the Bunkr platform.

This module provides:
    - Extraction of runtime variables from HTML/inline scripts
    - Fallback resolution of direct download endpoints for non-landing assets
    - Construction of CDN media paths
    - Retrieval of signed URLs via Bunkr signing API
    - Robust retry logic with exponential backoff for network resilience
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlparse, urlunparse

import aiohttp

from src.config import (
    BUNKR_API,
    DEFAULT_HEADERS,
    DOWNLOAD_API,
    DOWNLOAD_FILE_PAGE,
    JS_VARS_COMP,
    SIGN_URL_COMP,
)
from src.enums import HTTPStatus

if TYPE_CHECKING:
    from bs4 import BeautifulSoup


_DEFAULT_MAX_RETRIES = 3
_DEFAULT_BASE_DELAY = 2.0
_DEFAULT_TIMEOUT = 10

_HEXADECIMAL_BASE = 16
_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")
_CLIENT_ERROR_MIN = 400
_CLIENT_ERROR_MAX = 500

# In-memory cache of the most recently discovered signing endpoint, reused for
# non-landing assets (e.g. archives) whose item pages do not embed signUrl.
_SIGN_URL_CACHE: dict[str, str | None] = {"url": None}


def unescape_js_path(value: str) -> str:
    """Normalize JavaScript-escaped URL fragments."""
    value = _UNICODE_ESCAPE_RE.sub(
        lambda match: chr(int(match.group(1), _HEXADECIMAL_BASE)),
        value,
    )
    return value.replace(r"\/", "/").replace(r"\\", "\\")


def extract_page_vars(soup: BeautifulSoup) -> dict[str, str]:
    """Extract CDN/runtime variables from inline script tags."""
    for script in soup.find_all("script"):
        if script.string and "var jsCDN" in script.string:
            matches = JS_VARS_COMP.findall(script.string)
            return {key: unescape_js_path(value).strip("'\"") for key, value in matches}

    return {}


def extract_sign_url(soup: BeautifulSoup | None) -> str | None:
    """Extract the dynamic signing service URL from inline script tags."""
    if soup is None:
        return None

    for script in soup.find_all("script"):
        script_text = script.string or script.get_text()
        if not script_text:
            continue

        match = SIGN_URL_COMP.search(script_text)
        if match:
            return unescape_js_path(match.group(1))

    return None


def extract_file_id(soup: BeautifulSoup) -> str | None:
    """Extract file identifier from HTML script metadata."""
    script = soup.find("script", attrs={"data-file-id": True})
    if not script:
        return None

    return script.get("data-file-id")


def _get_download_page_url(soup: BeautifulSoup | None, file_id: str) -> str:
    """Resolve the direct download landing page URL for a file identifier."""
    if soup is not None:
        suffix = f"/file/{file_id}"
        for anchor in soup.find_all("a", href=True):
            href = str(anchor["href"])
            if href.rstrip("/").endswith(suffix):
                return href

    return f"{DOWNLOAD_FILE_PAGE}/{file_id}"


def _is_non_retryable_client_error(err: aiohttp.ClientResponseError) -> bool:
    """Return True for 4xx client errors other than 429 Too Many Requests."""
    return (
        _CLIENT_ERROR_MIN <= err.status < _CLIENT_ERROR_MAX
        and err.status != HTTPStatus.TOO_MANY_REQUESTS
    )


async def _request_json(
    session: aiohttp.ClientSession,
    method: str,
    api_url: str,
    *,
    json: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
) -> dict[str, object] | None:
    # Force gzip/deflate for non-landing page assets to avoid Brotli (br) responses
    # from the download API.
    headers = {"Accept-Encoding": "gzip, deflate"} if method.upper() == "POST" else None
    timeout = aiohttp.ClientTimeout(total=_DEFAULT_TIMEOUT)

    for attempt in range(1, _DEFAULT_MAX_RETRIES + 1):
        try:
            async with session.request(
                method,
                api_url,
                json=json,
                params=params,
                headers=headers,
                timeout=timeout,
            ) as response:
                response.raise_for_status()
                return await response.json()

        except aiohttp.ClientResponseError as err:
            if _is_non_retryable_client_error(err):
                return None

            if attempt < _DEFAULT_MAX_RETRIES:
                delay = _DEFAULT_BASE_DELAY * (2 ** (attempt - 1))
                await asyncio.sleep(delay)

        except (aiohttp.ClientError, asyncio.TimeoutError):
            if attempt < _DEFAULT_MAX_RETRIES:
                delay = _DEFAULT_BASE_DELAY * (2 ** (attempt - 1))
                await asyncio.sleep(delay)

    return None


async def _fetch_sign_url_from_page(
    session: aiohttp.ClientSession,
    page_url: str,
) -> str | None:
    """Fetch a download landing page and extract its embedded signing service URL."""
    headers = {**DEFAULT_HEADERS, "Accept-Encoding": "gzip, deflate"}
    timeout = aiohttp.ClientTimeout(total=_DEFAULT_TIMEOUT)

    for attempt in range(1, _DEFAULT_MAX_RETRIES + 1):
        try:
            async with session.get(
                page_url,
                headers=headers,
                timeout=timeout,
            ) as response:
                response.raise_for_status()
                html = await response.text()

            match = SIGN_URL_COMP.search(html)
            return unescape_js_path(match.group(1)) if match else None

        except aiohttp.ClientResponseError as err:
            if _is_non_retryable_client_error(err):
                return None

            if attempt < _DEFAULT_MAX_RETRIES:
                delay = _DEFAULT_BASE_DELAY * (2 ** (attempt - 1))
                await asyncio.sleep(delay)

        except (aiohttp.ClientError, asyncio.TimeoutError):
            if attempt < _DEFAULT_MAX_RETRIES:
                delay = _DEFAULT_BASE_DELAY * (2 ** (attempt - 1))
                await asyncio.sleep(delay)

    return None


async def _request_signature(
    session: aiohttp.ClientSession,
    media_path: str,
    soup: BeautifulSoup | None,
    file_id: str | None,
) -> dict[str, object] | None:
    """Request a signed token using the page's dynamic signing endpoint.

    Resolution order for the signing endpoint:
        1. ``signUrl`` / ``SIGN_SERVICE_URL`` embedded in the item page HTML
        2. Cached signing endpoint discovered earlier in the session
        3. ``SIGN_SERVICE_URL`` fetched from the item's ``dl.bunkr.cr/file/<id>`` page
        4. Static fallback endpoint (``BUNKR_API``)
    """
    params = {"path": media_path}

    page_sign_url = extract_sign_url(soup)
    if page_sign_url:
        _SIGN_URL_CACHE["url"] = page_sign_url
        return await _request_json(session, "GET", page_sign_url, params=params)

    cached_sign_url = _SIGN_URL_CACHE["url"]
    if cached_sign_url:
        data = await _request_json(session, "GET", cached_sign_url, params=params)
        if data is not None:
            return data

        # Cached endpoint may have rotated; clear it before refreshing.
        _SIGN_URL_CACHE["url"] = None

    if file_id:
        download_page_url = _get_download_page_url(soup, file_id)
        fresh_sign_url = await _fetch_sign_url_from_page(session, download_page_url)
        if fresh_sign_url and fresh_sign_url != cached_sign_url:
            _SIGN_URL_CACHE["url"] = fresh_sign_url
            return await _request_json(session, "GET", fresh_sign_url, params=params)

    if cached_sign_url is None:
        return await _request_json(session, "GET", BUNKR_API, params=params)

    return None


async def get_download_response(
    session: aiohttp.ClientSession,
    file_id: str,
) -> str | None:
    """Fetch unsigned download URL for non-landing page assets.

    Used for file types that do not expose CDN variables (e.g. archives, videos).

    Retries with exponential backoff on network-related failures. Returns None instead
    of raising if all attempts fail, so the caller can skip the file gracefully without
    aborting the whole session.
    """
    data = await _request_json(
        session,
        "POST",
        DOWNLOAD_API,
        json={"id": file_id},
    )
    if not data:
        return None

    # Guard against unexpected API response shapes so that a schema change raises a
    # warning rather than an unhandled KeyError.
    base_url = data.get("mediafiles")
    path = data.get("path")

    if not base_url or not path:
        return None

    parsed_url = urlparse(base_url)
    return urlunparse(parsed_url._replace(path=path))


async def get_api_response(
    session: aiohttp.ClientSession,
    soup: BeautifulSoup | None = None,
) -> str | None:
    """Resolve and sign a Bunkr media URL using CDN or fallback pipeline.

    Resolution strategy:
        1. Extract CDN base URL from inline JavaScript (jsCDN)
        2. If missing, fallback to direct download endpoint
        3. Build media path from available source
        4. Request signed URL token from the page's dynamic signing API

    Retries transient signing API failures with exponential backoff. Returns None if
    the media URL cannot be resolved or all signing attempts fail, allowing the caller
    to skip the file without crashing the session.
    """
    page_vars = extract_page_vars(soup) if soup else {}
    cdn_url = page_vars.get("jsCDN")
    file_id = extract_file_id(soup) if soup else None

    # Only use the direct download endpoint when no JS vars are present, which
    # indicates an asset type without a standard landing page.
    unsigned_url = (
        await get_download_response(session, file_id)
        if file_id and not page_vars
        else None
    )

    base_url = cdn_url or unsigned_url
    if not base_url:
        return None

    media_path = unquote(urlparse(base_url).path)
    data = await _request_signature(session, media_path, soup, file_id)
    if not data:
        return None

    token = data.get("token")
    expires_at = data.get("ex")

    if token and expires_at:
        return f"{base_url}?token={token}&ex={expires_at}"

    # API responded but returned no token -> return plain CDN URL.
    return cdn_url
