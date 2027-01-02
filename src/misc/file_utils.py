"""Utilities functions for file input and output operations.

It includes methods to read the contents of a file and to write content to a file,
with optional support for clearing the file.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from src import config
from src.config import (
    BACKUP_FOLDER,
    DOWNLOAD_FOLDER,
    MAX_FILENAME_LEN,
    URLS_FILE,
    VALID_CHARACTERS_REGEX,
)
from src.models import DownloadInfo

if TYPE_CHECKING:
    from src.enums import FailedReason, SkippedReason


def read_file(filename: str) -> list[str]:
    """Read the contents of a file and returns a list of its lines."""
    with Path(filename).open(encoding="utf-8") as file:
        return file.read().splitlines()


def write_file(filename: str, content: str = "") -> None:
    """Write content to a specified file.

    If content is not provided, the file is cleared.
    """
    with Path(filename).open("w", encoding="utf-8") as file:
        file.write(content)


def append_suffix(path: str | Path, suffix: str) -> Path:
    """Append a suffix to the filename without replacing its extension."""
    path = Path(path)
    return path.with_name(path.name + suffix)


def log_session_start() -> None:
    """Append a session start marker to the session log."""
    session_start = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with Path(config.SESSION_LOG).open("a", encoding="utf-8") as log_file:
        log_file.write(f"\n--- Session started {session_start} UTC ---\n")


def write_on_session_log(
    content: str | DownloadInfo,
    *,
    reason: FailedReason | SkippedReason | None = None,
    outcome: str | None = None,
) -> None:
    """Append a structured entry to the session log file."""
    # Base entry: either extract fields from DownloadInfo or use the raw message
    entry = (
        {
            "task": content.task,
            "filename": content.filename,
            "download_link": content.download_link,
            "item_url": content.item_url,
        }
        if isinstance(content, DownloadInfo)
        else {"message": content}
    )

    # Include optional metadata if provided
    if outcome:
        entry["outcome"] = outcome

    if reason:
        entry["reason"] = reason.name

    # Append the entry to the session log file
    with Path(config.SESSION_LOG).open("a", encoding="utf-8") as file:
        file.write(f"{entry}\n")


def format_directory_name(directory_name: str, directory_id: str | None) -> str | None:
    """Format a directory name by appending its ID in parentheses if the ID is provided.

    If the directory ID is `None`, only the directory name is returned.
    """
    if directory_name is None:
        return directory_id

    return f"{directory_name} ({directory_id})" if directory_id is not None else None


def sanitize_directory_name(directory_name: str) -> str:
    """Sanitize a given directory name by replacing invalid characters with underscores.

    Handles the invalid characters specific to Windows, macOS, and Linux.
    """
    invalid_chars_dict = {
        "nt": r'[\\/:*?"<>|]',  # Windows
        "posix": r"[/:]",       # macOS and Linux
    }
    invalid_chars = invalid_chars_dict.get(os.name)
    return re.sub(invalid_chars, "_", directory_name)


def create_download_directory(
    directory_name: str,
    custom_path: str | None = None,
    *,
    no_download_folder: bool = False,
) -> str:
    """Create a directory for downloads if it doesn't exist."""
    # Sanitizing the directory name (album ID), if provided
    sanitized_directory_name = (
        sanitize_directory_name(directory_name) if directory_name else None
    )

    # Determine the base download path.
    base_path = Path(custom_path or ".")  # default to current directory
    if not no_download_folder:
        base_path /= DOWNLOAD_FOLDER      # append DOWNLOAD_FOLDER only if needed

    # Albums containing a single file will be directly downloaded into the 'Downloads'
    # folder, without creating a subfolder for the album ID.
    download_path = (
        base_path / sanitized_directory_name if sanitized_directory_name else base_path
    )

    # Create the directory if it doesn't exist
    try:
        download_path.mkdir(parents=True, exist_ok=True)

    except OSError:
        logging.warning("Error creating 'Downloads' directory.")
        sys.exit(1)

    return str(download_path)


def create_urls_file_backup() -> None:
    """Create a timestamped backup of the URLs file in the configured backup folder."""
    backup_folder = Path(BACKUP_FOLDER)

    try:
        backup_folder.mkdir(parents=True, exist_ok=True)

    except OSError:
        logging.warning("Error creating 'Backups' directory.")
        sys.exit(1)

    timestamp = datetime.now(timezone.utc).strftime("%d%m%Y_%H%M%S")
    backup_file = Path(f"URLs_{timestamp}.bak")
    shutil.copy2(URLS_FILE, backup_folder / backup_file)


def remove_invalid_characters(text: str) -> str:
    """Remove invalid characters from the input string.

    This function keeps only letters (both uppercase and lowercase), digits, spaces,
    hyphens ('-'), and underscores ('_').
    """
    return re.sub(VALID_CHARACTERS_REGEX, "", text)


def truncate_filename(filename: str) -> str:
    """Truncate the filename to fit within the maximum byte length."""
    filename_path = Path(filename)
    name = remove_invalid_characters(filename_path.stem)
    extension = filename_path.suffix

    if len(name) > MAX_FILENAME_LEN:
        available_len = MAX_FILENAME_LEN - len(extension)
        name = name[:available_len]

    formatted_filename = f"{name}{extension}"
    return str(filename_path.with_name(formatted_filename))


def choose_existing_filename(
    download_path: str | Path,
    candidates: list[str],
    *,
    fallback: str | None = None,
) -> str:
    """Pick an already-downloaded filename, otherwise the preferred stable name.

    ``candidates`` is ordered by preference. When no candidate exists yet, ``fallback``
    (usually the filename saved for this item in album state) is kept so pending part
    files continue to resume and names do not change between runs.
    """
    names: list[str] = []
    for name in ([fallback] if fallback else []) + list(candidates):
        if name and name not in names:
            names.append(name)

    for name in names:
        if (Path(download_path) / truncate_filename(name)).exists():
            return name

    return fallback or (names[0] if names else "")


def reserve_unique_filename(
    filename: str,
    reserved_names: set[str] | None = None,
) -> str:
    """Pick the first filename not yet claimed in this run, using '(N)' suffixes.

    Only names reserved earlier in the same run are avoided; files already on disk are
    deliberately NOT taken into account. Numbering exists to separate distinct items of
    the same album that share an original filename, so a given item must resolve to the
    same name on every run -- otherwise a re-run would pick a fresh '(N)' name for an
    item that is already downloaded and fetch it all over again. Files that already
    exist are handled later, by the regular already-downloaded skip.
    """
    index = 0

    while True:
        candidate = _build_numbered_filename(filename, index)
        if not reserved_names or candidate not in reserved_names:
            return candidate

        index += 1


def matches_ignore_list(filename: str, ignore_list: list[str] | None) -> bool:
    """Return True if filename matches any word in the --ignore list."""
    return bool(ignore_list) and any(word in filename for word in ignore_list)


def matches_include_list(filename: str, include_list: list[str] | None) -> bool:
    """Return True if --include is set and filename matches none of its words.

    A True return means the file should be EXCLUDED (it failed to match the required
    include list), mirroring matches_ignore_list's "should exclude" semantics so both
    predicates compose the same way at call sites.
    """
    return bool(include_list) and all(word not in filename for word in include_list)


def _build_numbered_filename(filename: str, index: int) -> str:
    """Return filename formatted as 'name (index).ext' when index > 0.

    The base name is sanitized and truncated so the extension and numbering suffix
    always fit within MAX_FILENAME_LEN.
    """
    filename_path = Path(filename)
    extension = filename_path.suffix
    base_name = remove_invalid_characters(filename_path.stem) or "file"
    suffix = "" if index == 0 else f" ({index})"

    available_len = max(1, MAX_FILENAME_LEN - len(extension) - len(suffix))
    base_name = base_name[:available_len]

    numbered_filename = f"{base_name}{suffix}{extension}"
    return str(filename_path.with_name(numbered_filename))
