"""One-off repair: append &offerId=... to auto_order_jobs.chat_url.

Prod incident: auto-order rows were saved with a chat_url built without an
offer id; the reply watcher (app/browser/hello_1688.py
::_saved_1688_chat_open_state) then fails every watch with wrong_offer_id,
because it must match the opened chat's offer against the task's product_url.
New rows are fixed at the source (app/services/order_list_parser.py appends
the offer id while assembling chat_url, and order_automsg_service passes the
same normalized URL into NegotiationTask); this script repairs the existing
auto_order_jobs rows.

For every auto_order_jobs row with a non-empty chat_url: derive the offer id
from product_url and append &offerId=<id> when the chat_url does not pin an
offer id yet.  Idempotent: rows already carrying an offer id, rows without an
offer id in product_url and rows without chat_url are left untouched, and a
second run changes nothing.

Scope note: only auto_order_jobs.chat_url is repaired here.  NegotiationTask
rows created before the fix keep their old supplier_chat_url; if a specific
task still fails as wrong_offer_id, repair it with the browser-based
/repair_1688_chat_url <task_id> command.

Usage (repo checkout, writes nothing without --apply):
  python scripts/maintenance/fix_automsg_chat_urls.py --dry-run \
      --db commercial_app.db
  python scripts/maintenance/fix_automsg_chat_urls.py --apply \
      --db commercial_app.db

Without --db the sqlite path is taken from the DATABASE_URL environment
variable (sqlite URL only), so the script can run on the VPS next to the app.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse


_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.order_automsg_models import AutoOrderJob  # noqa: E402
from app.services.order_list_parser import chat_url_with_offer_id  # noqa: E402

# Case-insensitive query keys that already pin an offer id in a chat URL
# (same keys the watcher's _chat_url_matches_offer_id accepts for it).
_PINNED_OFFER_QUERY_KEY_RE = re.compile(r"(?:^|&)(?:offerid|offer_id)=", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class ChatUrlRepair:
    job_id: int
    order_id: str
    old_chat_url: str
    new_chat_url: str


@dataclass(slots=True)
class RepairSummary:
    db_path: str
    apply: bool
    scanned: int = 0
    no_chat_url: int = 0
    already_pinned: int = 0
    no_offer_in_product_url: int = 0
    changed: list[ChatUrlRepair] = field(default_factory=list)


def _chat_url_pins_offer_id(chat_url: str) -> bool:
    """True when the chat URL query already carries an offerId-like key."""

    try:
        query = urlparse(chat_url).query or ""
    except ValueError:
        return False
    return _PINNED_OFFER_QUERY_KEY_RE.search(query) is not None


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


def repair_database(db_path: Path, *, apply: bool) -> RepairSummary:
    """Repair pass over auto_order_jobs; writes only when apply is True."""

    summary = RepairSummary(db_path=str(db_path), apply=apply)
    engine = create_engine(f"sqlite:///{db_path.as_posix()}", future=True)
    try:
        with Session(engine) as session:
            jobs = session.execute(
                select(AutoOrderJob).order_by(AutoOrderJob.id)
            ).scalars().all()
            for job in jobs:
                summary.scanned += 1
                chat_url = str(job.chat_url or "").strip()
                if not chat_url:
                    summary.no_chat_url += 1
                    continue
                new_chat_url = str(
                    chat_url_with_offer_id(chat_url, job.product_url) or ""
                ).strip()
                if not new_chat_url or new_chat_url == chat_url:
                    if _chat_url_pins_offer_id(chat_url):
                        summary.already_pinned += 1
                    else:
                        summary.no_offer_in_product_url += 1
                    continue
                if _chat_url_pins_offer_id(chat_url):
                    # The helper never rewrites a URL that already pins an
                    # offer id; only an unrelated cleanup could differ.
                    summary.already_pinned += 1
                    continue
                if not _chat_url_pins_offer_id(new_chat_url):
                    # Not an offerId append (e.g. whitespace-only normalization).
                    summary.no_offer_in_product_url += 1
                    continue
                summary.changed.append(
                    ChatUrlRepair(
                        job_id=int(job.id),
                        order_id=str(job.order_id),
                        old_chat_url=chat_url,
                        new_chat_url=new_chat_url,
                    )
                )
                if apply:
                    job.chat_url = new_chat_url
            if apply and summary.changed:
                session.commit()
    finally:
        engine.dispose()
    return summary


def print_summary(summary: RepairSummary) -> None:
    mode = "APPLY" if summary.apply else "DRY-RUN (nothing written; rerun with --apply)"
    print(f"fix_automsg_chat_urls db={summary.db_path} mode={mode}")
    print(
        f"scanned={summary.scanned} changed={len(summary.changed)} "
        f"already_pinned={summary.already_pinned} "
        f"no_offer_in_product_url={summary.no_offer_in_product_url} "
        f"no_chat_url={summary.no_chat_url}"
    )
    for repair in summary.changed:
        print(
            f"changed job id={repair.job_id} order_id={repair.order_id}\n"
            f"  old: {repair.old_chat_url}\n"
            f"  new: {repair.new_chat_url}"
        )
    if not summary.changed:
        print("changed list: (empty) — nothing needed repairing")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    write_mode = parser.add_mutually_exclusive_group(required=True)
    write_mode.add_argument(
        "--apply",
        action="store_true",
        help="write the repaired chat_url values back to auto_order_jobs",
    )
    write_mode.add_argument(
        "--dry-run",
        action="store_true",
        help="only print what would change (default behavior made explicit)",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="path to the sqlite database file (default: sqlite path of DATABASE_URL)",
    )
    args = parser.parse_args(argv)

    db_path = resolve_db_path(args.db)
    if not db_path.exists():
        print(f"database file not found: {db_path}")
        return 2
    summary = repair_database(db_path, apply=bool(args.apply))
    print_summary(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
