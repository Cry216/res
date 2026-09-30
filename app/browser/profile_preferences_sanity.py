from __future__ import annotations

import logging
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Final


logger = logging.getLogger(__name__)

MAX_PREFERENCES_BYTES: Final = 64 * 1024 * 1024
MAX_EXTENSION_DESCRIPTION_PAYLOAD_BYTES: Final = 1024 * 1024
MAX_JSON_DEPTH: Final = 256
_CHUNK_BYTES: Final = 1024 * 1024
_NON_WHITESPACE = re.compile(br"[^ \t\r\n]")
_STRING_SPECIAL = re.compile(br'["\\]')
_TOKEN_END = re.compile(br"[ \t\r\n,\]}]")
_RELEVANT_KEYS: Final = {
    b"extensions": "extensions",
    b"settings": "settings",
    b"manifest": "manifest",
    b"description": "description",
}


class _InvalidPreferences(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ProfilePreferencesSanity:
    safe: bool
    reason: str
    preferences_bytes: int | None
    maximum_extension_description_payload_bytes: int | None = None


@dataclass(slots=True)
class _Frame:
    kind: str
    path: tuple[str, ...] | None
    state: str
    pending_key: str | None = None


class _Cursor:
    __slots__ = ("fd", "data", "index", "bytes_read")

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.data = b""
        self.index = 0
        self.bytes_read = 0

    def _fill(self) -> bool:
        if self.index < len(self.data):
            return True
        self.data = os.read(self.fd, _CHUNK_BYTES)
        self.index = 0
        if not self.data:
            return False
        self.bytes_read += len(self.data)
        return True

    def next_non_whitespace(self) -> int | None:
        while self._fill():
            match = _NON_WHITESPACE.search(self.data, self.index)
            if match is None:
                self.index = len(self.data)
                continue
            self.index = match.start() + 1
            return self.data[match.start()]
        return None

    def scan_string(self, *, capture_relevant_key: bool) -> tuple[int, str | None]:
        payload_bytes = 0
        captured = bytearray()
        capture_possible = capture_relevant_key
        while self._fill():
            match = _STRING_SPECIAL.search(self.data, self.index)
            if match is None:
                length = len(self.data) - self.index
                payload_bytes += length
                if capture_possible:
                    if len(captured) + length <= 11:
                        captured.extend(self.data[self.index :])
                    else:
                        capture_possible = False
                self.index = len(self.data)
                continue

            special_index = match.start()
            length = special_index - self.index
            payload_bytes += length
            if capture_possible:
                if len(captured) + length <= 11:
                    captured.extend(self.data[self.index : special_index])
                else:
                    capture_possible = False
            special = self.data[special_index]
            self.index = special_index + 1
            if special == 0x22:
                relevant = _RELEVANT_KEYS.get(bytes(captured)) if capture_possible else None
                return payload_bytes, relevant

            payload_bytes += 2
            capture_possible = False
            escaped = self.next_byte()
            if escaped is None:
                raise _InvalidPreferences("unterminated_string_escape")
            if escaped == 0x75:
                for _index in range(4):
                    if self.next_byte() is None:
                        raise _InvalidPreferences("unterminated_unicode_escape")
                payload_bytes += 4

        raise _InvalidPreferences("unterminated_string")

    def next_byte(self) -> int | None:
        if not self._fill():
            return None
        value = self.data[self.index]
        self.index += 1
        return value

    def scan_scalar(self) -> None:
        while self._fill():
            match = _TOKEN_END.search(self.data, self.index)
            if match is None:
                self.index = len(self.data)
                continue
            self.index = match.start()
            return
        return


def _child_path(parent: tuple[str, ...] | None, key: str | None) -> tuple[str, ...] | None:
    if parent == () and key == "extensions":
        return ("extensions",)
    if parent == ("extensions",) and key == "settings":
        return ("extensions", "settings")
    if parent == ("extensions", "settings"):
        return ("extensions", "settings", "*")
    if parent == ("extensions", "settings", "*") and key == "manifest":
        return ("extensions", "settings", "*", "manifest")
    if parent == ("extensions", "settings", "*", "manifest") and key == "description":
        return ("extensions", "settings", "*", "manifest", "description")
    return None


def _scan_preferences(fd: int) -> tuple[int, int]:
    cursor = _Cursor(fd)
    stack: list[_Frame] = []
    root_done = False
    maximum_description = 0

    def begin_value(first: int, path: tuple[str, ...] | None) -> None:
        nonlocal root_done, maximum_description
        if len(stack) + 1 > MAX_JSON_DEPTH:
            raise _InvalidPreferences("maximum_depth_exceeded")
        if first == 0x7B:
            if stack:
                stack[-1].state = "waiting_child"
            stack.append(_Frame("object", path, "key_or_end"))
            return
        if first == 0x5B:
            if stack:
                stack[-1].state = "waiting_child"
            stack.append(_Frame("array", None, "value_or_end"))
            return
        if first == 0x22:
            payload_bytes, _unused = cursor.scan_string(capture_relevant_key=False)
            if path == ("extensions", "settings", "*", "manifest", "description"):
                maximum_description = max(maximum_description, payload_bytes)
            finish_value()
            return
        if first in b",]}:":
            raise _InvalidPreferences("unexpected_value_delimiter")
        cursor.scan_scalar()
        finish_value()

    def finish_value() -> None:
        nonlocal root_done
        if stack:
            parent = stack[-1]
            parent.state = "comma_or_end"
            parent.pending_key = None
        else:
            root_done = True

    first = cursor.next_non_whitespace()
    if first is None:
        raise _InvalidPreferences("empty_json")
    begin_value(first, ())

    while not root_done:
        if not stack:
            raise _InvalidPreferences("parser_stack_empty")
        frame = stack[-1]
        value = cursor.next_non_whitespace()
        if value is None:
            raise _InvalidPreferences("unexpected_eof")

        if frame.kind == "object":
            if frame.state in {"key_or_end", "key_required"}:
                if value == 0x7D and frame.state == "key_or_end":
                    stack.pop()
                    finish_value()
                    continue
                if value != 0x22:
                    raise _InvalidPreferences("object_key_expected")
                _payload, frame.pending_key = cursor.scan_string(capture_relevant_key=True)
                frame.state = "colon"
                continue
            if frame.state == "colon":
                if value != 0x3A:
                    raise _InvalidPreferences("object_colon_expected")
                frame.state = "value"
                continue
            if frame.state == "value":
                begin_value(value, _child_path(frame.path, frame.pending_key))
                continue
            if frame.state == "comma_or_end":
                if value == 0x2C:
                    frame.state = "key_required"
                    continue
                if value == 0x7D:
                    stack.pop()
                    finish_value()
                    continue
                raise _InvalidPreferences("object_comma_or_end_expected")
            raise _InvalidPreferences("object_state_invalid")

        if frame.state in {"value_or_end", "value_required"}:
            if value == 0x5D and frame.state == "value_or_end":
                stack.pop()
                finish_value()
                continue
            begin_value(value, None)
            continue
        if frame.state == "comma_or_end":
            if value == 0x2C:
                frame.state = "value_required"
                continue
            if value == 0x5D:
                stack.pop()
                finish_value()
                continue
            raise _InvalidPreferences("array_comma_or_end_expected")
        raise _InvalidPreferences("array_state_invalid")

    if cursor.next_non_whitespace() is not None:
        raise _InvalidPreferences("trailing_non_whitespace")
    return cursor.bytes_read, maximum_description


def check_profile_preferences(
    user_data_dir: Path,
    profile_directory: str,
) -> ProfilePreferencesSanity:
    preferences_path = user_data_dir / profile_directory / "Preferences"
    try:
        before = os.lstat(preferences_path)
    except FileNotFoundError:
        return ProfilePreferencesSanity(True, "preferences_missing", None, 0)
    except OSError:
        return ProfilePreferencesSanity(False, "preferences_unreadable", None)
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
        return ProfilePreferencesSanity(False, "preferences_not_regular_file", before.st_size)
    if before.st_size > MAX_PREFERENCES_BYTES:
        return ProfilePreferencesSanity(False, "preferences_size_limit_exceeded", before.st_size)

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(preferences_path, flags)
    except OSError:
        return ProfilePreferencesSanity(False, "preferences_unreadable", before.st_size)
    try:
        opened = os.fstat(fd)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_dev != before.st_dev
            or opened.st_ino != before.st_ino
            or opened.st_size != before.st_size
        ):
            return ProfilePreferencesSanity(False, "preferences_changed_before_scan", before.st_size)
        try:
            bytes_read, maximum_description = _scan_preferences(fd)
        except (OSError, _InvalidPreferences):
            return ProfilePreferencesSanity(False, "preferences_invalid_or_unreadable", before.st_size)
        after = os.fstat(fd)
        if (
            bytes_read != opened.st_size
            or after.st_size != opened.st_size
            or after.st_mtime_ns != opened.st_mtime_ns
            or after.st_ino != opened.st_ino
        ):
            return ProfilePreferencesSanity(False, "preferences_changed_during_scan", before.st_size)
        if maximum_description >= MAX_EXTENSION_DESCRIPTION_PAYLOAD_BYTES:
            return ProfilePreferencesSanity(
                False,
                "extension_description_limit_exceeded",
                before.st_size,
                maximum_description,
            )
        return ProfilePreferencesSanity(
            True,
            "preferences_sane",
            before.st_size,
            maximum_description,
        )
    finally:
        os.close(fd)


def _reserve_oversized_preferences_backup_path(profile_dir: Path) -> Path:
    timestamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    candidate = profile_dir / f"Preferences.oversized.{timestamp}.bak"
    uniqueness = 0
    while candidate.exists():
        uniqueness += 1
        candidate = profile_dir / f"Preferences.oversized.{timestamp}.{uniqueness}.bak"
    return candidate


def _prune_oversized_preferences_backups(profile_dir: Path) -> tuple[str, ...]:
    try:
        backups = sorted(profile_dir.glob("Preferences.oversized.*.bak"))
    except OSError:
        return ()
    removable = max(len(backups) - 3, 0)
    pruned: list[str] = []
    for backup in backups[:removable]:
        try:
            backup.unlink()
        except OSError:
            continue
        pruned.append(backup.name)
    return tuple(pruned)


def heal_oversized_preferences(
    user_data_dir: Path,
    profile_directory: str,
    *,
    previous: ProfilePreferencesSanity,
) -> ProfilePreferencesSanity:
    """Move an oversized Preferences file aside so Chrome regenerates it.

    Only the exact reason "preferences_size_limit_exceeded" reaches this path;
    every other sanity failure and every heal failure keeps blocking startup.
    """
    preferences_path = user_data_dir / profile_directory / "Preferences"
    try:
        stat_result = os.lstat(preferences_path)
    except FileNotFoundError:
        return previous
    except OSError:
        return previous
    if stat.S_ISLNK(stat_result.st_mode) or not stat.S_ISREG(stat_result.st_mode):
        return previous
    if stat_result.st_size <= MAX_PREFERENCES_BYTES:
        return previous
    backup_path = _reserve_oversized_preferences_backup_path(preferences_path.parent)
    try:
        os.rename(preferences_path, backup_path)
    except OSError:
        logger.warning(
            "1688_profile_preferences_self_heal_failed "
            "reason=preferences_rename_failed old_bytes=%d",
            stat_result.st_size,
        )
        return previous
    pruned_backups = _prune_oversized_preferences_backups(preferences_path.parent)
    logger.warning(
        "1688_profile_preferences_self_heal context=preferences_size_limit_exceeded "
        "old_bytes=%d renamed_to=%s pruned_backup_count=%d",
        stat_result.st_size,
        backup_path.name,
        len(pruned_backups),
    )
    return check_profile_preferences(user_data_dir, profile_directory)
