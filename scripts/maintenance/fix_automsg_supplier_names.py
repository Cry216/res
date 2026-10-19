"""One-off repair: backfill auto_order_jobs.supplier_name_cn and reset the
supplier_name_mismatch failures so MSG2 gets a fair attempt.

Prod incident (19.10): rows created by the pre-f4002c7 backlog build carry a
RUSSIAN display name in supplier_name (the old build translated it at
creation), while the MSG2 header check compares that value against the
CHINESE name shown in the 1688 chat header — it never matched, so every job
hard-failed as supplier_name_mismatch BEFORE any MSG2 was sent.

The service now accepts several header candidates per job
(supplier_name_cn, supplier_name, touid suffix).  This script fills
supplier_name_cn for the historical rows and resets the failed jobs.

CN names are taken from the bot journal lines emitted by the mismatch guard:

    order_automsg_supplier_mismatch order_id=... expected=<RU> actual=<CN>

expected (the stored RU name) is unique per supplier, so the journal joins to
the DB on supplier_name (the logged order_id was wrongly the telegram_user_id
— fixed in the same change that added supplier_name_cn).  Explicit pairs can
be added or overridden with --pair "RU=CN" and/or --map-file (one
"RU<TAB>CN" per line); explicit sources win over the journal.

The logged actual= is a whole chat-header blob (unread-count badge + nick +
"N分钟前" marker + glued duplicate), not a clean name.  The nick is therefore
resolved per row: the touid suffix when it carries CJK AND is confirmed
present in the header text (exactly the fact the MSG2 guard checks),
otherwise the first CJK token of the header.  --fix-cn additionally
re-resolves rows that already carry a supplier_name_cn and overwrites garbage
(prod 20.10: five rows got the badge digit "2"/"6") without touching
statuses or timers.

For every auto_order_jobs row:
- supplier_name_cn is backfilled when empty and supplier_name is known to the
  mapping (the stored supplier_name itself is never modified);
- rows still status='failed' with last_error='supplier_name_mismatch', a CN
  candidate after the backfill and msg1_sent_at set are reset to
  waiting_msg2 with attempts=1, last_error=NULL, msg2_sent_at=NULL — exactly
  the state of a job whose MSG1 was delivered and whose MSG2 timer has
  already passed.  If the header still does not match, the send check fails
  again BEFORE anything is sent (safe by design).
Rows that stay failed without a CN candidate, or failed without a delivered
MSG1, are reported and left untouched.

Idempotent: a second run backfills nothing and resets nothing.

Usage (repo checkout, writes nothing without --apply):
  python scripts/maintenance/fix_automsg_supplier_names.py --dry-run \
      --db data_commercial/app.db --journal journal.txt
  python scripts/maintenance/fix_automsg_supplier_names.py --apply \
      --db data_commercial/app.db --journal journal.txt \
      --pair "Нинбо Динчжэ Электронная Коммерция Лтд.=宁波鼎哲道具有限公司"

Without --db the sqlite path is taken from the DATABASE_URL environment
variable (sqlite URL only), so the script can run on the VPS next to the app.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping
from urllib.parse import unquote


_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.order_automsg_models import AutoOrderJob, AutoOrderJobStatus  # noqa: E402
from app.services.supplier_display import supplier_display_name  # noqa: E402

MISMATCH_ERROR = "supplier_name_mismatch"
RESET_ATTEMPTS = 1

# Journal line of the mismatch guard.  expected (RU display name, may contain
# spaces) is matched lazily up to the FIRST " actual=" key; actual captures
# the WHOLE rest of the line — the raw chat-header blob (badge digits, nick,
# "N分钟前" markers, glued duplicates) — and the nick is resolved from it per
# row by resolve_cn_name (touid suffix verified in the header, else first CJK
# token).  Nothing is anchored beyond that: journald/syslog suffixes must not
# break the match (prod lesson 20.10: an end anchor matched 0 of 7 lines, and
# a \S+ token capture grabbed the unread-count badge digit instead of the
# nick).  The logged order_id is ignored: the pre-fix build logged
# telegram_user_id there, so the join key is expected, not order_id.
_MISMATCH_LINE_RE = re.compile(
    r"order_automsg_supplier_mismatch\b.*?\bexpected=(.+?)\s+actual=(.+)$"
)


# The header blob the guard logged as actual= is NOT a clean name: it mixes
# the unread-count badge, the shop nick, a "N分钟前" marker and a glued
# duplicate of the whole contact line (prod sample 20.10:
# "6 宁波鼎哲道具有限公司 58分钟前 客服评价邀请 6宁波鼎哲道具有限公司58分钟前客服评价邀请").
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_BARE_TIME_MARKERS = frozenset({"小时前", "分钟前", "天前", "刚刚"})
_GLUED_TIME_MARKER_RE = re.compile(r"\d+(?:分钟|小时|天)前")


def _is_time_marker(chunk: str) -> bool:
    """'58分钟前'/'2小时前' glued forms — and bare '小时前' when the hour
    count is a separate word ('2 小时前', prod sample of the Cixi Yifanke
    row 20.10: the bare marker was picked as the 'nick')."""

    if chunk in _BARE_TIME_MARKERS:
        return True
    return bool(_GLUED_TIME_MARKER_RE.fullmatch(chunk))


def extract_nick_from_header(header: str) -> str | None:
    """Best-effort shop nick from a chat-header blob.

    The nick is the first whitespace-separated piece that carries CJK text,
    is not a pure badge digit and is not a time marker ("N分钟前" /
    "N小时前" / bare "小时前"); badge digits glued to the nick are stripped.
    Returns None when no such piece exists.
    """

    for chunk in str(header or "").split():
        if not chunk or chunk.isdigit() or _is_time_marker(chunk):
            continue
        if not _CJK_RE.search(chunk):
            continue
        nick = chunk.lstrip("0123456789")
        if nick:
            return nick
    return None


def resolve_cn_name(*, journal_actual: str, supplier_touid: str | None) -> tuple[str | None, str]:
    """Authoritative nick for a row.

    Preferred source: the touid suffix (cnalichn<nick> -> nick) when it is
    confirmed present in the logged header text — that is exactly the fact
    the MSG2 guard verifies.  Works for CJK nicks AND for latin display
    names: some shops show their bare login in the chat header (prod id=2:
    header '2 yifankezhiyi 1小时前 ...', touid cnalichnyifankezhiyi).
    Fallback: the first CJK token of the header (rows whose touid suffix is
    not shown verbatim).  Returns (nick, source); (None, "unresolved") when
    neither works.
    """

    header = str(journal_actual or "").strip()
    suffix = supplier_display_name(str(supplier_touid or "")).strip()
    if suffix and suffix in header:
        return suffix, "touid_suffix_verified_in_header"
    nick = extract_nick_from_header(header)
    if nick:
        return nick, "header_token"
    return None, "unresolved"


@dataclass(frozen=True, slots=True)
class JournalParse:
    """Result of parsing one journal/log file (with diagnostics)."""

    lines: int
    matched: list[tuple[str, str]]
    first_unmatched: str | None


@dataclass(frozen=True, slots=True)
class CnCorrection:
    job_id: int
    order_id: str
    old_supplier_name_cn: str
    new_supplier_name_cn: str
    source: str
    header_sample: str


@dataclass(frozen=True, slots=True)
class UnresolvedRow:
    job_id: int
    order_id: str
    header_sample: str


@dataclass(frozen=True, slots=True)
class BackfillChange:
    job_id: int
    order_id: str
    supplier_name: str
    supplier_name_cn: str


@dataclass(frozen=True, slots=True)
class JobReset:
    job_id: int
    order_id: str
    supplier_name_cn: str


@dataclass(slots=True)
class RepairSummary:
    db_path: str
    apply: bool
    scanned: int = 0
    already_cn: int = 0
    backfilled: list[BackfillChange] = field(default_factory=list)
    reset: list[JobReset] = field(default_factory=list)
    failed_no_cn: list[BackfillChange] = field(default_factory=list)
    failed_no_msg1: list[BackfillChange] = field(default_factory=list)
    corrected: list[CnCorrection] = field(default_factory=list)
    unresolved: list[UnresolvedRow] = field(default_factory=list)


def _normalized_key(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "")).casefold()


def parse_journal(path: Path) -> JournalParse:
    """Extract (expected, actual) pairs from a bot journal/log text file."""

    matched: list[tuple[str, str]] = []
    first_unmatched: str | None = None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise SystemExit(f"cannot read journal file {path}: {exc}") from exc
    for line in lines:
        match = _MISMATCH_LINE_RE.search(line)
        if not match:
            if first_unmatched is None and line.strip():
                first_unmatched = line
            continue
        expected = str(match.group(1) or "").strip()
        actual = str(match.group(2) or "").strip()
        if expected and actual:
            matched.append((expected, actual))
    return JournalParse(
        lines=len(lines),
        matched=matched,
        first_unmatched=first_unmatched,
    )


def parse_map_file(path: Path) -> list[tuple[str, str]]:
    """Extract (expected, actual) pairs from a TSV file (RU<TAB>CN per line)."""

    pairs: list[tuple[str, str]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise SystemExit(f"cannot read map file {path}: {exc}") from exc
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if "\t" in text:
            expected, _, actual = text.partition("\t")
        else:
            expected, _, actual = text.partition("=")
        expected = expected.strip()
        actual = actual.strip()
        if expected and actual:
            pairs.append((expected, actual))
    return pairs


def build_name_mapping(
    *,
    journal_paths: Iterable[Path] = (),
    pairs: Iterable[str] = (),
    map_file: Path | None = None,
) -> dict[str, str]:
    """expected RU name -> actual CN name; later sources win over earlier."""

    mapping: dict[str, str] = {}

    def _add(expected: str, actual: str) -> None:
        expected = str(expected or "").strip()
        actual = str(actual or "").strip()
        if expected and actual:
            mapping[expected] = actual

    for journal_path in journal_paths:
        parsed = parse_journal(journal_path)
        print(
            f"journal {journal_path}: lines={parsed.lines} "
            f"matched={len(parsed.matched)}",
            file=sys.stderr,
        )
        if parsed.lines and not parsed.matched and parsed.first_unmatched is not None:
            sample = parsed.first_unmatched[:300]
            print(
                f"journal WARNING: 0 lines matched; first line repr: {sample!r}",
                file=sys.stderr,
            )
        for expected, actual in parsed.matched:
            _add(expected, actual)
    if map_file is not None:
        for expected, actual in parse_map_file(map_file):
            _add(expected, actual)
    for raw_pair in pairs:
        expected, sep, actual = str(raw_pair or "").partition("=")
        if not sep:
            raise SystemExit(f"--pair must look like \"RU=CN\", got: {raw_pair!r}")
        _add(expected, actual)

    normalized = {_normalized_key(expected): actual for expected, actual in mapping.items()}
    return _NameMapping(mapping, normalized)


class _NameMapping(Mapping[str, str]):
    """Exact-name lookup with a whitespace/case-insensitive fallback."""

    def __init__(self, exact: dict[str, str], normalized: dict[str, str]) -> None:
        self._exact = exact
        self._normalized = normalized

    def __getitem__(self, key: str) -> str:
        if key in self._exact:
            return self._exact[key]
        return self._normalized[_normalized_key(key)]

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        return key in self._exact or _normalized_key(key) in self._normalized

    def __iter__(self):
        return iter(self._exact)

    def __len__(self) -> int:
        return len(self._exact)


def _lookup(name_map: Mapping[str, str], supplier_name: str) -> str | None:
    key = str(supplier_name or "").strip()
    if not key:
        return None
    if key in name_map:
        return str(name_map[key]).strip()
    return None


def _sqlite_path_from_database_url(url: str) -> Path | None:
    """File path of a sqlite DATABASE_URL; None for other dialects."""

    raw = str(url or "").strip()
    if not raw.startswith("sqlite"):
        return None
    rest = raw.split("://", 1)[1] if "://" in raw else ""
    rest = unquote(rest)
    if rest.startswith("/"):
        rest = rest[1:]  # sqlite:///./app.db -> ./app.db, ///C:/x -> C:/x
    return Path(rest) if rest else None


def resolve_db_path(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    from app.core.config import DATABASE_URL

    derived = _sqlite_path_from_database_url(DATABASE_URL)
    if derived is not None:
        return derived
    raise SystemExit(
        "Cannot derive a sqlite path from DATABASE_URL; pass --db <path> explicitly."
    )


def repair_database(
    db_path: Path,
    *,
    apply: bool,
    name_map: Mapping[str, str],
    fix_cn: bool = False,
) -> RepairSummary:
    """Repair pass over auto_order_jobs; writes only when apply is True.

    fix_cn additionally re-resolves supplier_name_cn for rows that already
    carry a value and overwrites it when the journal-derived nick differs
    (prod 20.10: five rows got a badge digit instead of the nick).  Statuses
    and timers are never touched by fix_cn.
    """

    summary = RepairSummary(db_path=str(db_path), apply=apply)
    engine = create_engine(f"sqlite:///{db_path.as_posix()}", future=True)
    try:
        with Session(engine) as session:
            jobs = (
                session.execute(select(AutoOrderJob).order_by(AutoOrderJob.id))
                .scalars()
                .all()
            )
            for job in jobs:
                summary.scanned += 1
                supplier_name = str(job.supplier_name or "").strip()
                cn_name = str(job.supplier_name_cn or "").strip()
                is_mismatch_failed = (
                    str(job.status or "") == AutoOrderJobStatus.FAILED.value
                    and str(job.last_error or "") == MISMATCH_ERROR
                )

                mapped_header = _lookup(name_map, supplier_name)
                resolved: str | None = None
                source = "unresolved"
                if mapped_header is not None:
                    resolved, source = resolve_cn_name(
                        journal_actual=mapped_header,
                        supplier_touid=job.supplier_touid,
                    )

                if not cn_name:
                    if resolved:
                        cn_name = resolved
                        summary.backfilled.append(
                            BackfillChange(
                                job_id=int(job.id),
                                order_id=str(job.order_id),
                                supplier_name=supplier_name,
                                supplier_name_cn=resolved,
                            )
                        )
                        if apply:
                            job.supplier_name_cn = resolved
                    else:
                        summary.unresolved.append(
                            UnresolvedRow(
                                job_id=int(job.id),
                                order_id=str(job.order_id),
                                header_sample=str(mapped_header or "")[:120],
                            )
                        )
                elif fix_cn and resolved and resolved != cn_name:
                    summary.corrected.append(
                        CnCorrection(
                            job_id=int(job.id),
                            order_id=str(job.order_id),
                            old_supplier_name_cn=cn_name,
                            new_supplier_name_cn=resolved,
                            source=source,
                            header_sample=str(mapped_header or "")[:160],
                        )
                    )
                    cn_name = resolved
                    if apply:
                        job.supplier_name_cn = resolved
                else:
                    summary.already_cn += 1

                if not is_mismatch_failed:
                    continue
                identity = BackfillChange(
                    job_id=int(job.id),
                    order_id=str(job.order_id),
                    supplier_name=supplier_name,
                    supplier_name_cn=cn_name,
                )
                if job.msg1_sent_at is None:
                    # MSG1 was never delivered for this order; resetting it to
                    # waiting_msg2 would skip MSG1 entirely.  Report, don't touch.
                    summary.failed_no_msg1.append(identity)
                    continue
                if not cn_name:
                    # No verified CN name: the header check would likely fail
                    # again.  Report so the boss can decide; leave failed.
                    summary.failed_no_cn.append(identity)
                    continue
                summary.reset.append(
                    JobReset(
                        job_id=int(job.id),
                        order_id=str(job.order_id),
                        supplier_name_cn=cn_name,
                    )
                )
                if apply:
                    job.status = AutoOrderJobStatus.WAITING_MSG2.value
                    job.attempts = RESET_ATTEMPTS
                    job.last_error = None
                    job.msg2_sent_at = None
            if apply and (summary.backfilled or summary.reset or summary.corrected):
                session.commit()
    finally:
        engine.dispose()
    return summary


def print_summary(summary: RepairSummary) -> None:
    mode = "APPLY" if summary.apply else "DRY-RUN (nothing written; rerun with --apply)"
    print(f"fix_automsg_supplier_names db={summary.db_path} mode={mode}")
    print(
        f"scanned={summary.scanned} backfilled={len(summary.backfilled)} "
        f"already_cn={summary.already_cn} reset={len(summary.reset)} "
        f"corrected={len(summary.corrected)} unresolved={len(summary.unresolved)} "
        f"failed_no_cn={len(summary.failed_no_cn)} "
        f"failed_no_msg1={len(summary.failed_no_msg1)}"
    )
    for change in summary.backfilled:
        print(
            f"backfill job id={change.job_id} order_id={change.order_id}\n"
            f"  supplier_name: {change.supplier_name}\n"
            f"  supplier_name_cn -> {change.supplier_name_cn}"
        )
    for reset in summary.reset:
        print(
            f"reset job id={reset.job_id} order_id={reset.order_id}\n"
            f"  failed(supplier_name_mismatch) -> waiting_msg2 "
            f"(attempts=1, last_error=NULL, msg2_sent_at=NULL)\n"
            f"  supplier_name_cn: {reset.supplier_name_cn}"
        )
    for correction in summary.corrected:
        print(
            f"corrected job id={correction.job_id} order_id={correction.order_id}\n"
            f"  supplier_name_cn: {correction.old_supplier_name_cn} -> "
            f"{correction.new_supplier_name_cn} ({correction.source})\n"
            f"  header sample: {correction.header_sample!r}"
        )
    for unresolved in summary.unresolved:
        print(
            f"unresolved job id={unresolved.job_id} order_id={unresolved.order_id}\n"
            f"  header sample: {unresolved.header_sample!r}"
        )
    for stuck in summary.failed_no_cn:
        print(
            f"left failed (no CN candidate) job id={stuck.job_id} "
            f"order_id={stuck.order_id} supplier_name={stuck.supplier_name}"
        )
    for anomalous in summary.failed_no_msg1:
        print(
            f"left failed (msg1_sent_at is NULL) job id={anomalous.job_id} "
            f"order_id={anomalous.order_id} supplier_name={anomalous.supplier_name}"
        )
    if not (
        summary.backfilled
        or summary.reset
        or summary.corrected
        or summary.unresolved
        or summary.failed_no_cn
        or summary.failed_no_msg1
    ):
        print("nothing to do — all rows already consistent")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    write_mode = parser.add_mutually_exclusive_group(required=True)
    write_mode.add_argument(
        "--apply",
        action="store_true",
        help="backfill supplier_name_cn and reset the mismatch-failed jobs",
    )
    write_mode.add_argument(
        "--dry-run",
        action="store_true",
        help="only print what would change (default behavior made explicit)",
    )
    parser.add_argument(
        "--fix-cn",
        action="store_true",
        help="also re-resolve supplier_name_cn for rows that already carry a value "
        "and overwrite garbage (statuses/timers are never touched)",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="path to the sqlite database file (default: sqlite path of DATABASE_URL)",
    )
    parser.add_argument(
        "--journal",
        type=Path,
        action="append",
        default=None,
        help="bot journal/log text file with order_automsg_supplier_mismatch lines (repeatable)",
    )
    parser.add_argument(
        "--pair",
        action="append",
        default=None,
        metavar="RU=CN",
        help="explicit expected=actual pair; wins over the journal (repeatable)",
    )
    parser.add_argument(
        "--map-file",
        type=Path,
        default=None,
        help="TSV file with one 'RU<TAB>CN' pair per line; wins over the journal",
    )
    args = parser.parse_args(argv)

    name_map = build_name_mapping(
        journal_paths=args.journal or (),
        pairs=args.pair or (),
        map_file=args.map_file,
    )
    if not name_map:
        print(
            "no name pairs: pass --journal <file> (order_automsg_supplier_mismatch lines), "
            "--map-file <tsv> or --pair \"RU=CN\""
        )
        return 2

    db_path = resolve_db_path(args.db)
    if not db_path.exists():
        print(f"database file not found: {db_path}")
        return 2
    summary = repair_database(
        db_path,
        apply=bool(args.apply),
        name_map=name_map,
        fix_cn=bool(args.fix_cn),
    )
    print_summary(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
