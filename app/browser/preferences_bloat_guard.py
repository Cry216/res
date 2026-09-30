"""Streaming bloat guard for Chrome Preferences extensions.settings.

Single-pass byte-level scanner over the Preferences file: measures the
serialized size of the ``extensions.settings`` subtree and its per-extension
entries without loading the file into memory. Powers two controls:

- the clean-shutdown growth guard (wired into the 1688 browser cleanup
  lifecycle in ``app.browser.hello_1688``),
- one-off bloat reports (``scripts/maintenance/dump_preferences_bloat_report.py``),
- the clean-shutdown component-manifest strip: Chrome's Network Speech
  Synthesis component entry caches its manifest under
  ``extensions.settings["fignfifoniblkonapihmkfakmlgkbkcf"]["manifest"]`` and
  every browser session re-encodes the cached copy's non-ASCII byte sequences
  one more time (mojibake stacking), roughly doubling the payload per session
  until the file hits the oversized-Preferences self-heal. After the growth
  log the strip drops that single manifest key once it exceeds 1 MiB of
  actual UTF-8; Chrome is not running at clean shutdown and rebuilds the
  cache entry on the next start.

The scanner never raises for unreadable or malformed files: callers receive a
result with a non-``ok`` status and must treat that as "unmeasurable".
"""

from __future__ import annotations

import heapq
import json
import logging
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Final


logger = logging.getLogger(__name__)

DEFAULT_TOP_EXTENSIONS: Final = 5
DEFAULT_REPORT_TOP_EXTENSIONS: Final = 20
EXTENSIONS_SETTINGS_GROWTH_WARNING_BYTES: Final = 10 * 1024 * 1024
EXTENSIONS_SETTINGS_BASELINE_ATTRIBUTE: Final = "_uc_extensions_settings_baseline_bytes"
COMPONENT_MANIFEST_STRIP_EXTENSION_ID: Final = "fignfifoniblkonapihmkfakmlgkbkcf"
COMPONENT_MANIFEST_STRIP_THRESHOLD_BYTES: Final = 1024 * 1024
# Aligned with profile_preferences_sanity.MAX_PREFERENCES_BYTES: above this
# the file is the oversized-Preferences self-heal's domain, not ours.
COMPONENT_MANIFEST_STRIP_MAX_SOURCE_BYTES: Final = 64 * 1024 * 1024
_CHUNK_BYTES: Final = 1024 * 1024
_MAX_JSON_DEPTH: Final = 256
_NON_WHITESPACE = re.compile(rb"[^ \t\r\n]")
_STRING_SPECIAL = re.compile(rb'["\\]')
_TOKEN_END = re.compile(rb"[ \t\r\n,}\]]")
_SETTINGS_PATH: Final = (b"extensions", b"settings")


@dataclass(frozen=True, slots=True)
class ExtensionBloatEntry:
    extension_id: str
    serialized_bytes: int
    from_webstore: bool | None = None
    first_install_time: str | None = None


@dataclass(frozen=True, slots=True)
class ExtensionsSettingsBloat:
    status: str
    preferences_bytes: int | None = None
    settings_total_bytes: int | None = None
    extensions_count: int = 0
    top_extensions: tuple[ExtensionBloatEntry, ...] = ()


@dataclass(frozen=True, slots=True)
class ExtensionsSettingsGrowth:
    baseline_bytes: int | None
    shutdown_bytes: int
    growth_bytes: int | None
    warning_emitted: bool


@dataclass(frozen=True, slots=True)
class ComponentManifestStrip:
    status: str
    freed_bytes: int = 0
    preferences_bytes_before: int | None = None
    preferences_bytes_after: int | None = None


class _InvalidPreferences(RuntimeError):
    pass


class _Cursor:
    __slots__ = ("_fd", "_buffer", "_index", "_bytes_read")

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._buffer = b""
        self._index = 0
        self._bytes_read = 0

    @property
    def position(self) -> int:
        return self._bytes_read - len(self._buffer) + self._index

    def _fill(self) -> bool:
        if self._index < len(self._buffer):
            return True
        self._buffer = os.read(self._fd, _CHUNK_BYTES)
        self._index = 0
        if not self._buffer:
            return False
        self._bytes_read += len(self._buffer)
        return True

    def advance(self) -> int | None:
        if not self._fill():
            return None
        value = self._buffer[self._index]
        self._index += 1
        return value

    def next_non_whitespace(self) -> int | None:
        while self._fill():
            match = _NON_WHITESPACE.search(self._buffer, self._index)
            if match is None:
                self._index = len(self._buffer)
                continue
            self._index = match.start() + 1
            return self._buffer[match.start()]
        return None

    def scan_string(self, *, capture: bool) -> bytes:
        # The opening quote is already consumed by the caller
        # (next_non_whitespace / begin_value), mirroring the sanity scanner.
        pieces: list[bytes] = []
        while True:
            if self._index >= len(self._buffer) and not self._fill():
                raise _InvalidPreferences("unterminated_string")
            match = _STRING_SPECIAL.search(self._buffer, self._index)
            if match is None:
                if capture:
                    pieces.append(self._buffer[self._index :])
                self._index = len(self._buffer)
                continue
            if capture:
                pieces.append(self._buffer[self._index : match.start()])
            special = self._buffer[match.start()]
            self._index = match.start() + 1
            if special == 0x22:
                return b"".join(pieces)
            escaped = self.advance()
            if escaped is None:
                raise _InvalidPreferences("unterminated_string_escape")
            if escaped == 0x75:
                for _index in range(4):
                    if self.advance() is None:
                        raise _InvalidPreferences("unterminated_unicode_escape")
                if capture:
                    pieces.append(b"?")
            elif capture:
                pieces.append(bytes((escaped,)))

    def scan_scalar(self) -> bytes:
        pieces: list[bytes] = []
        while True:
            if self._index >= len(self._buffer) and not self._fill():
                if pieces:
                    return b"".join(pieces)
                raise _InvalidPreferences("unterminated_scalar")
            match = _TOKEN_END.search(self._buffer, self._index)
            if match is None:
                pieces.append(self._buffer[self._index :])
                self._index = len(self._buffer)
                continue
            pieces.append(self._buffer[self._index : match.start()])
            self._index = match.start()
            return b"".join(pieces)


@dataclass(slots=True)
class _Frame:
    kind: str
    state: str
    path: tuple[bytes | None, ...]
    pending_key: bytes | None = None
    role: str = "plain"
    span_start: int | None = None
    extension_id: bytes | None = None
    from_webstore: bool | None = None
    first_install_time: bytes | None = None


def _is_settings_entry_path(path: tuple[bytes | None, ...]) -> bool:
    return (
        len(path) == 3
        and path[0] == b"extensions"
        and path[1] == b"settings"
        and isinstance(path[2], bytes)
    )


def _scan_extensions_settings(
    cursor: _Cursor,
    *,
    top: int,
) -> tuple[int | None, int, list[ExtensionBloatEntry]]:
    settings_total: int | None = None
    extensions_count = 0
    sequence = 0
    heap: list[tuple[int, int, bytes, bool | None, bytes | None]] = []
    stack: list[_Frame] = []
    root_done = False

    def push_heap(size: int, frame: _Frame) -> None:
        nonlocal sequence
        sequence += 1
        candidate = (
            size,
            sequence,
            frame.extension_id or b"",
            frame.from_webstore,
            frame.first_install_time,
        )
        if len(heap) < top:
            heapq.heappush(heap, candidate)
        elif size > heap[0][0]:
            heapq.heapreplace(heap, candidate)

    def on_frame_closed(frame: _Frame) -> None:
        nonlocal settings_total, extensions_count
        if frame.span_start is None:
            return
        if frame.role == "settings_container":
            if settings_total is None:
                settings_total = cursor.position - frame.span_start
        elif frame.role == "extension_entry":
            extensions_count += 1
            push_heap(cursor.position - frame.span_start, frame)

    def finish_value() -> None:
        nonlocal root_done
        if stack:
            stack[-1].state = "comma_or_end"
        else:
            root_done = True

    def begin_value(
        first: int,
        value_start: int,
        value_path: tuple[bytes | None, ...],
    ) -> None:
        if len(stack) + 1 > _MAX_JSON_DEPTH:
            raise _InvalidPreferences("maximum_depth_exceeded")
        parent = stack[-1] if stack else None
        if first == 0x7B:
            role = "plain"
            span_start: int | None = None
            extension_id: bytes | None = None
            if value_path == _SETTINGS_PATH and settings_total is None:
                role = "settings_container"
                span_start = value_start
            elif _is_settings_entry_path(value_path):
                role = "extension_entry"
                span_start = value_start
                extension_id = value_path[2]
            stack.append(
                _Frame(
                    "object",
                    "key_or_end",
                    value_path,
                    role=role,
                    span_start=span_start,
                    extension_id=extension_id,
                )
            )
            return
        if first == 0x5B:
            stack.append(_Frame("array", "value_or_end", value_path))
            return
        if first == 0x22:
            capture = (
                parent is not None
                and parent.role == "extension_entry"
                and len(value_path) == 4
                and _is_settings_entry_path(value_path[:3])
                and value_path[3] == b"first_install_time"
            )
            payload = cursor.scan_string(capture=capture)
            if capture and parent is not None:
                parent.first_install_time = payload
            finish_value()
            return
        if first in b",]}:":
            raise _InvalidPreferences("unexpected_value_delimiter")
        if (
            parent is not None
            and parent.role == "extension_entry"
            and len(value_path) == 4
            and _is_settings_entry_path(value_path[:3])
            and value_path[3] == b"from_webstore"
            and first in (0x74, 0x66)
        ):
            parent.from_webstore = first == 0x74
        cursor.scan_scalar()
        finish_value()

    first = cursor.next_non_whitespace()
    if first is None:
        raise _InvalidPreferences("empty_json")
    begin_value(first, cursor.position - 1, ())

    while not root_done:
        if not stack:
            raise _InvalidPreferences("parser_stack_empty")
        frame = stack[-1]
        value = cursor.next_non_whitespace()
        if value is None:
            raise _InvalidPreferences("unexpected_eof")

        if frame.kind == "object":
            if frame.state in ("key_or_end", "key_required"):
                if value == 0x7D and frame.state == "key_or_end":
                    stack.pop()
                    on_frame_closed(frame)
                    finish_value()
                    continue
                if value != 0x22:
                    raise _InvalidPreferences("object_key_expected")
                frame.pending_key = cursor.scan_string(capture=True)
                frame.state = "colon"
                continue
            if frame.state == "colon":
                if value != 0x3A:
                    raise _InvalidPreferences("object_colon_expected")
                frame.state = "value"
                continue
            if frame.state == "value":
                if frame.pending_key is None:
                    raise _InvalidPreferences("object_key_missing")
                begin_value(value, cursor.position - 1, frame.path + (frame.pending_key,))
                continue
            if frame.state == "comma_or_end":
                if value == 0x2C:
                    frame.state = "key_required"
                    continue
                if value == 0x7D:
                    stack.pop()
                    on_frame_closed(frame)
                    finish_value()
                    continue
                raise _InvalidPreferences("object_comma_or_end_expected")
            raise _InvalidPreferences("object_state_invalid")

        if frame.state in ("value_or_end", "value_required"):
            if value == 0x5D and frame.state == "value_or_end":
                stack.pop()
                on_frame_closed(frame)
                finish_value()
                continue
            begin_value(value, cursor.position - 1, frame.path + (None,))
            continue
        if frame.state == "comma_or_end":
            if value == 0x2C:
                frame.state = "value_required"
                continue
            if value == 0x5D:
                stack.pop()
                on_frame_closed(frame)
                finish_value()
                continue
            raise _InvalidPreferences("array_comma_or_end_expected")
        raise _InvalidPreferences("array_state_invalid")

    if cursor.next_non_whitespace() is not None:
        raise _InvalidPreferences("trailing_non_whitespace")

    entries = [
        ExtensionBloatEntry(
            extension_id=extension_id.decode("ascii", errors="replace"),
            serialized_bytes=size,
            from_webstore=from_webstore,
            first_install_time=(
                first_install_time.decode("ascii", errors="replace")
                if first_install_time is not None
                else None
            ),
        )
        for size, _sequence, extension_id, from_webstore, first_install_time in heap
    ]
    entries.sort(key=lambda entry: (-entry.serialized_bytes, entry.extension_id))
    return settings_total, extensions_count, entries


def preferences_file_path(user_data_dir: Path | str, profile_directory: str) -> Path:
    return Path(user_data_dir) / profile_directory / "Preferences"


def measure_extensions_settings_bloat(
    preferences_path: Path | str,
    *,
    top: int = DEFAULT_TOP_EXTENSIONS,
) -> ExtensionsSettingsBloat:
    path = Path(preferences_path)
    try:
        before = os.lstat(path)
    except FileNotFoundError:
        return ExtensionsSettingsBloat("preferences_missing")
    except OSError:
        return ExtensionsSettingsBloat("preferences_unreadable")
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
        return ExtensionsSettingsBloat("preferences_not_regular_file", before.st_size)

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return ExtensionsSettingsBloat("preferences_unreadable", before.st_size)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_size != before.st_size:
            return ExtensionsSettingsBloat("preferences_changed_before_scan", before.st_size)
        try:
            settings_total, extensions_count, entries = _scan_extensions_settings(
                _Cursor(fd),
                top=max(1, int(top)),
            )
        except (_InvalidPreferences, OSError):
            return ExtensionsSettingsBloat("preferences_invalid", before.st_size)
        return ExtensionsSettingsBloat(
            "ok",
            before.st_size,
            settings_total,
            extensions_count,
            tuple(entries),
        )
    finally:
        os.close(fd)


def capture_extensions_settings_baseline(
    user_data_dir: Path | str,
    profile_directory: str,
) -> int | None:
    """Serialized size of extensions.settings before Chrome starts, or None."""
    bloat = measure_extensions_settings_bloat(
        preferences_file_path(user_data_dir, profile_directory),
        top=1,
    )
    if bloat.status != "ok" or bloat.settings_total_bytes is None:
        return None
    return bloat.settings_total_bytes


def strip_oversized_component_manifest(
    preferences_path: Path | str,
    *,
    extension_id: str = COMPONENT_MANIFEST_STRIP_EXTENSION_ID,
    threshold_bytes: int = COMPONENT_MANIFEST_STRIP_THRESHOLD_BYTES,
    max_source_bytes: int = COMPONENT_MANIFEST_STRIP_MAX_SOURCE_BYTES,
) -> ComponentManifestStrip:
    """Remove one bloated cached component-extension manifest from Preferences.

    Touches only ``extensions.settings[<extension_id>]["manifest"]``; every
    other key of that entry and the rest of the file stay byte-for-byte the
    same content. The threshold is compared against the manifest's actual
    UTF-8 size (``ensure_ascii=False``), not an ASCII-escaped projection, so
    unicode-heavy manifests are not over-counted. The rewrite is atomic: temp
    file in the same directory, fsync, mode preserved, ``os.replace``. Files
    larger than ``max_source_bytes`` are left to the oversized-Preferences
    self-heal in ``profile_preferences_sanity``.
    """
    path = Path(preferences_path)
    try:
        stat_result = os.lstat(path)
    except FileNotFoundError:
        return ComponentManifestStrip("preferences_missing")
    except OSError:
        return ComponentManifestStrip("preferences_unreadable")
    if stat.S_ISLNK(stat_result.st_mode) or not stat.S_ISREG(stat_result.st_mode):
        return ComponentManifestStrip("preferences_not_regular_file", 0, stat_result.st_size)
    if stat_result.st_size > max_source_bytes:
        logger.info(
            "1688_component_manifest_strip_skipped reason=preferences_too_large "
            "preferences_bytes=%d limit_bytes=%d",
            stat_result.st_size,
            max_source_bytes,
        )
        return ComponentManifestStrip("preferences_too_large", 0, stat_result.st_size)

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as handle:
            raw = handle.read()
    except OSError:
        return ComponentManifestStrip("preferences_unreadable", 0, stat_result.st_size)
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ComponentManifestStrip("preferences_invalid", 0, stat_result.st_size)
    if not isinstance(document, dict):
        return ComponentManifestStrip("preferences_invalid", 0, stat_result.st_size)

    extensions = document.get("extensions")
    settings = extensions.get("settings") if isinstance(extensions, dict) else None
    entry = settings.get(extension_id) if isinstance(settings, dict) else None
    if not isinstance(entry, dict):
        return ComponentManifestStrip("extension_missing", 0, stat_result.st_size)
    if "manifest" not in entry:
        return ComponentManifestStrip("manifest_missing", 0, stat_result.st_size)
    manifest = entry["manifest"]

    try:
        manifest_bytes = len(json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return ComponentManifestStrip("preferences_invalid", 0, stat_result.st_size)
    if manifest_bytes <= threshold_bytes:
        return ComponentManifestStrip("below_threshold", 0, stat_result.st_size)

    del entry["manifest"]
    try:
        serialized = json.dumps(
            document, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        if json.loads(serialized.decode("utf-8")) != document:
            raise ValueError("roundtrip_mismatch")
    except (TypeError, ValueError):
        logger.warning(
            "1688_component_manifest_strip_failed reason=serialization_failed",
            exc_info=True,
        )
        return ComponentManifestStrip("strip_failed", 0, stat_result.st_size)

    temp_path = path.parent / f".{path.name}.strip.{os.getpid()}.tmp"
    try:
        temp_fd = os.open(
            temp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        with os.fdopen(temp_fd, "wb") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, stat.S_IMODE(stat_result.st_mode))
        os.replace(temp_path, path)
    except OSError:
        logger.warning(
            "1688_component_manifest_strip_failed reason=write_failed",
            exc_info=True,
        )
        try:
            temp_path.unlink()
        except OSError:
            pass
        return ComponentManifestStrip("strip_failed", 0, stat_result.st_size)
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass

    freed_bytes = max(stat_result.st_size - len(serialized), 0)
    logger.info(
        "1688_component_manifest_strip_freed context=clean_browser_shutdown "
        "extension_id=%s manifest_bytes=%d freed_bytes=%d "
        "preferences_bytes_before=%d preferences_bytes_after=%d",
        extension_id,
        manifest_bytes,
        freed_bytes,
        stat_result.st_size,
        len(serialized),
    )
    return ComponentManifestStrip(
        "stripped",
        freed_bytes,
        stat_result.st_size,
        len(serialized),
    )


def log_extensions_settings_shutdown_guard(
    user_data_dir: Path | str,
    profile_directory: str,
    *,
    baseline_bytes: int | None,
    growth_warning_bytes: int = EXTENSIONS_SETTINGS_GROWTH_WARNING_BYTES,
    top: int = DEFAULT_TOP_EXTENSIONS,
) -> ExtensionsSettingsGrowth | None:
    """Log the serialized extensions.settings size at clean browser shutdown.

    Emits an INFO record with the shutdown size on every measurable clean
    shutdown and a WARNING with the top offending extension ids when the
    subtree grew by more than ``growth_warning_bytes`` in one session. After
    the logging, strips the bloated cached Network Speech Synthesis component
    manifest (see :func:`strip_oversized_component_manifest`); Chrome is not
    running at this point, so the rewrite cannot race a live browser.
    """
    bloat = measure_extensions_settings_bloat(
        preferences_file_path(user_data_dir, profile_directory),
        top=top,
    )
    if bloat.status != "ok" or bloat.settings_total_bytes is None:
        return None
    growth = (
        None
        if baseline_bytes is None
        else bloat.settings_total_bytes - baseline_bytes
    )
    logger.info(
        "1688_extensions_settings_shutdown_size context=clean_browser_shutdown "
        "baseline_bytes=%s shutdown_bytes=%d growth_bytes=%s",
        baseline_bytes,
        bloat.settings_total_bytes,
        growth,
    )
    warning_emitted = False
    if growth is not None and growth > growth_warning_bytes:
        warning_emitted = True
        logger.warning(
            "1688_extensions_settings_bloat_detected context=clean_browser_shutdown "
            "growth_bytes=%d threshold_bytes=%d top_extensions=%s",
            growth,
            growth_warning_bytes,
            json.dumps(
                [
                    {
                        "extension_id": entry.extension_id,
                        "serialized_bytes": entry.serialized_bytes,
                        "from_webstore": entry.from_webstore,
                        "first_install_time": entry.first_install_time,
                    }
                    for entry in bloat.top_extensions
                ],
                ensure_ascii=False,
            ),
        )
    try:
        strip_oversized_component_manifest(
            preferences_file_path(user_data_dir, profile_directory)
        )
    except Exception:
        logger.warning(
            "1688_component_manifest_strip_failed context=clean_browser_shutdown",
            exc_info=True,
        )
    return ExtensionsSettingsGrowth(
        baseline_bytes=baseline_bytes,
        shutdown_bytes=bloat.settings_total_bytes,
        growth_bytes=growth,
        warning_emitted=warning_emitted,
    )
