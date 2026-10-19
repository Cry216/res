"""fix_automsg_supplier_names repair script: journal backfill + reset.

Loads scripts/maintenance/fix_automsg_supplier_names.py by path (same pattern
as test_fix_automsg_chat_urls_repair_is_idempotent) and exercises the repair
on a throwaway SQLite database: dry-run reports but writes nothing, apply
backfills supplier_name_cn from the mismatch journal and resets the
mismatch-failed jobs to waiting_msg2, and a second apply changes nothing
(idempotent).
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.db.order_automsg_models import AutoOrderJob, Base

RU_MASK = "Нинбо Динчжэ Электронная Коммерция Лтд."
CN_MASK = "宁波鼎哲道具有限公司"
RU_FLOWERS = "Фуцзянь Цзинхуэй ООО"
CN_FLOWERS = "福建兢辉环保科技有限公司"

# Journal excerpt mimicking the prod log: the mismatch guard logged
# telegram_user_id as order_id (the log-arg bug), expected carries the RU
# name (with spaces), actual the CN header name.
JOURNAL_TEXT = "\n".join(
    [
        "2026-10-19 21:14:03 order_automsg_supplier_mismatch order_id=1682256862 "
        f"expected={RU_MASK} actual={CN_MASK}",
        "2026-10-19 21:14:31 order_automsg_supplier_mismatch order_id=1682256862 "
        f"expected={RU_FLOWERS} actual={CN_FLOWERS}",
        "2026-10-19 21:15:02 unrelated line order_automsg_msg1_sent telegram_user_id=1",
    ]
) + "\n"


def _load_script() -> Any:
    script_path = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "maintenance"
        / "fix_automsg_supplier_names.py"
    )
    spec = importlib.util.spec_from_file_location("fix_automsg_supplier_names", script_path)
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    # dataclasses (from __future__ import annotations) resolve their string
    # annotations through sys.modules at class creation time.
    sys.modules[spec.name] = script
    spec.loader.exec_module(script)
    return script


def _utc(minutes_ago: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)


def _prepare_db(db_path: Path) -> None:
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    with engine.begin() as connection:
        Base.metadata.create_all(connection)
    with Session(engine) as session:
        session.add_all(
            [
                AutoOrderJob(  # mismatch-failed, journal knows the CN name -> reset
                    telegram_user_id=1682256862,
                    order_id="5127876037025145407",
                    supplier_name=RU_MASK,
                    supplier_touid="cnalichn宁波鼎哲道具有限公司",
                    chat_url="https://air.1688.com/app/x/def_cbu_web_im/index.html?touid=cnalichnx",
                    status="failed",
                    last_error="supplier_name_mismatch",
                    msg1_sent_at=_utc(180),
                    msg2_due_at=_utc(120),
                    msg2_sent_at=_utc(119),  # claim timestamp of the failed attempt
                    attempts=2,
                    task_id=29,
                ),
                AutoOrderJob(  # mismatch-failed, journal knows the CN name -> reset
                    telegram_user_id=1682256862,
                    order_id="5127368871034009014",
                    supplier_name=RU_FLOWERS,
                    supplier_touid="cnalichn兢辉辅料",
                    chat_url="https://air.1688.com/app/x/def_cbu_web_im/index.html?touid=cnalichny",
                    status="failed",
                    last_error="supplier_name_mismatch",
                    msg1_sent_at=_utc(170),
                    msg2_due_at=_utc(110),
                    msg2_sent_at=_utc(109),
                    attempts=2,
                    task_id=35,
                ),
                AutoOrderJob(  # waiting_msg2 without CN name: nothing to do here
                    telegram_user_id=1682256862,
                    order_id="5127546566039009014",
                    supplier_name="Шуюэ Гармент Ко., Лтд.",
                    supplier_touid="cnalichn舒月服装源头工厂",
                    status="waiting_msg2",
                    msg1_sent_at=_utc(160),
                    attempts=1,
                ),
                AutoOrderJob(  # mismatch-failed, journal has no pair -> left failed
                    telegram_user_id=1682256862,
                    order_id="5127546530045045024",
                    supplier_name="Совсем Неизвестный Поставщик ООО",
                    supplier_touid="cnalichnнеизвестный",
                    status="failed",
                    last_error="supplier_name_mismatch",
                    msg1_sent_at=_utc(150),
                    attempts=2,
                ),
                AutoOrderJob(  # mismatch-failed but MSG1 never sent -> untouched
                    telegram_user_id=1682256862,
                    order_id="5127546602035009014",
                    supplier_name="Иу Лошэн ООО",
                    supplier_touid="cnalichn落生饰品厂",
                    status="failed",
                    last_error="supplier_name_mismatch",
                    msg1_sent_at=None,
                    attempts=2,
                ),
            ]
        )
        session.commit()
    engine.dispose()


def _load_jobs(db_path: Path) -> dict[str, Any]:
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with Session(engine) as session:
            jobs = session.execute(select(AutoOrderJob)).scalars().all()
            rows = {str(job.order_id): job for job in jobs}
            for job in jobs:
                session.expunge(job)
            return rows
    finally:
        engine.dispose()


def test_repair_dry_run_reports_but_writes_nothing(tmp_path: Path) -> None:
    script = _load_script()
    journal = tmp_path / "journal.txt"
    journal.write_text(JOURNAL_TEXT, encoding="utf-8")
    db_path = tmp_path / "repair.db"
    _prepare_db(db_path)

    name_map = script.build_name_mapping(journal_paths=[journal])
    summary = script.repair_database(db_path, apply=False, name_map=name_map)

    assert summary.scanned == 5
    assert [change.order_id for change in summary.backfilled] == [
        "5127876037025145407",
        "5127368871034009014",
    ]
    assert [reset.order_id for reset in summary.reset] == [
        "5127876037025145407",
        "5127368871034009014",
    ]
    assert [stuck.order_id for stuck in summary.failed_no_cn] == ["5127546530045045024"]
    assert [stuck.order_id for stuck in summary.failed_no_msg1] == ["5127546602035009014"]

    jobs = _load_jobs(db_path)
    mask = jobs["5127876037025145407"]
    assert mask.supplier_name_cn is None
    assert mask.status == "failed"
    assert mask.attempts == 2
    assert mask.msg2_sent_at is not None


def test_repair_apply_backfills_and_resets(tmp_path: Path) -> None:
    script = _load_script()
    journal = tmp_path / "journal.txt"
    journal.write_text(JOURNAL_TEXT, encoding="utf-8")
    db_path = tmp_path / "repair.db"
    _prepare_db(db_path)

    name_map = script.build_name_mapping(journal_paths=[journal])
    summary = script.repair_database(db_path, apply=True, name_map=name_map)

    assert summary.apply is True
    assert len(summary.backfilled) == 2
    assert len(summary.reset) == 2

    jobs = _load_jobs(db_path)

    mask = jobs["5127876037025145407"]
    assert mask.supplier_name_cn == CN_MASK
    assert mask.supplier_name == RU_MASK  # RU name never rewritten (additive only)
    assert mask.status == "waiting_msg2"
    assert mask.attempts == 1
    assert mask.last_error is None
    assert mask.msg2_sent_at is None
    assert mask.msg1_sent_at is not None  # MSG1 history preserved
    assert mask.msg2_due_at is not None

    flowers = jobs["5127368871034009014"]
    assert flowers.supplier_name_cn == CN_FLOWERS
    assert flowers.status == "waiting_msg2"
    assert flowers.attempts == 1
    assert flowers.last_error is None
    assert flowers.msg2_sent_at is None

    # Rows outside the repair scope stay exactly as they were.
    shuyue = jobs["5127546566039009014"]
    assert shuyue.supplier_name_cn is None
    assert shuyue.status == "waiting_msg2"
    unknown = jobs["5127546530045045024"]
    assert unknown.supplier_name_cn is None
    assert unknown.status == "failed"
    assert unknown.last_error == "supplier_name_mismatch"
    no_msg1 = jobs["5127546602035009014"]
    assert no_msg1.supplier_name_cn is None
    assert no_msg1.status == "failed"


def test_repair_apply_is_idempotent(tmp_path: Path) -> None:
    script = _load_script()
    journal = tmp_path / "journal.txt"
    journal.write_text(JOURNAL_TEXT, encoding="utf-8")
    db_path = tmp_path / "repair.db"
    _prepare_db(db_path)

    name_map = script.build_name_mapping(journal_paths=[journal])
    first = script.repair_database(db_path, apply=True, name_map=name_map)
    assert len(first.backfilled) == 2
    assert len(first.reset) == 2

    second = script.repair_database(db_path, apply=True, name_map=name_map)
    assert second.backfilled == []
    assert second.reset == []
    assert second.already_cn == 2
    assert [stuck.order_id for stuck in second.failed_no_cn] == ["5127546530045045024"]
    assert [stuck.order_id for stuck in second.failed_no_msg1] == ["5127546602035009014"]


def test_build_name_mapping_precedence_and_parsing(tmp_path: Path) -> None:
    script = _load_script()
    journal = tmp_path / "journal.txt"
    journal.write_text(JOURNAL_TEXT, encoding="utf-8")

    # Journal parsing: lazy expected (RU name with spaces), first actual token.
    assert script.parse_journal(journal).matched == [
        (RU_MASK, CN_MASK),
        (RU_FLOWERS, CN_FLOWERS),
    ]
    try:
        script.parse_journal(tmp_path / "missing.txt")
        raise AssertionError("expected SystemExit for a missing journal file")
    except SystemExit:
        pass

    map_file = tmp_path / "map.tsv"
    map_file.write_text(f"{RU_FLOWERS}\t兢辉辅料\n# comment\n", encoding="utf-8")

    # Explicit sources win over the journal: map-file over journal, pairs over everything.
    mapping = script.build_name_mapping(
        journal_paths=[journal],
        map_file=map_file,
        pairs=[f"{RU_MASK}=另一家店铺"],
    )
    assert mapping[RU_MASK] == "另一家店铺"
    assert mapping[RU_FLOWERS] == "兢辉辅料"

    # Lookup falls back to whitespace/case-insensitive keys.
    assert mapping["  Нинбо   Динчжэ Электронная   Коммерция Лтд. "] == "另一家店铺"
    assert "неизвестное имя" not in mapping


def test_parse_journal_tolerates_trailing_fields(tmp_path: Path) -> None:
    """Journald/syslog may append fields after the CN name; match must hold.

    Prod lesson 20.10: the strict end anchor matched 0 of the 7 journald
    lines, so the repair aborted with 'no name pairs' before doing anything.
    """

    script = _load_script()
    journal = tmp_path / "journal.txt"
    journal.write_text(
        "\n".join(
            [
                "Oct 19 21:14:03 vds38209 python[4012]: 2026-10-19 21:14:03,123 WARNING "
                "[app.services.order_automsg_service] order_automsg_supplier_mismatch "
                f"order_id=1682256862 expected={RU_MASK} actual={CN_MASK}",
                "Oct 19 21:14:31 vds38209 python[4012]: 2026-10-19 21:14:31,456 WARNING "
                "[app.services.order_automsg_service] order_automsg_supplier_mismatch "
                f"order_id=1682256862 expected={RU_FLOWERS} actual={CN_FLOWERS} [bot]",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    parsed = script.parse_journal(journal)
    assert parsed.lines == 2
    # actual captures the whole rest of the line (raw header blob);
    # nick resolution happens later, per row.
    assert parsed.matched == [
        (RU_MASK, CN_MASK),
        (RU_FLOWERS, CN_FLOWERS + " [bot]"),
    ]
    assert parsed.first_unmatched is None


def test_parse_journal_reports_unmatched_lines(tmp_path: Path, capsys: Any) -> None:
    """0 matched lines from a non-empty journal are reported with a repr sample."""

    script = _load_script()
    journal = tmp_path / "journal.txt"
    journal.write_text("совсем не те строки\n", encoding="utf-8")

    mapping = script.build_name_mapping(journal_paths=[journal])
    assert len(mapping) == 0

    captured = capsys.readouterr()
    assert "matched=0" in captured.err
    assert "совсем не те строки" in captured.err


def test_extract_nick_and_resolve_cn_name() -> None:
    """Nick extraction from the prod header blob + touid-suffix preference."""

    script = _load_script()

    mask_header = (
        "6 宁波鼎哲道具有限公司 58分钟前 客服评价邀请 "
        "6宁波鼎哲道具有限公司58分钟前客服评价邀请"
    )
    shuyue_header = "2 舒月服装源头工厂 40分钟前 有的呢 2舒月服装源头工厂40分钟前有的呢"

    assert script.extract_nick_from_header(mask_header) == "宁波鼎哲道具有限公司"
    assert script.extract_nick_from_header(shuyue_header) == "舒月服装源头工厂"
    assert script.extract_nick_from_header("兢辉辅料 5分钟前") == "兢辉辅料"
    assert script.extract_nick_from_header("58分钟前 6") is None
    assert script.extract_nick_from_header("") is None
    # Prod 20.10 (Cixi Yifanke): hour markers split into two words — the bare
    # '小时前' must be skipped, the nick after it wins.
    assert (
        script.extract_nick_from_header("2 小时前 慈溪易凡科服饰 客服评价邀请")
        == "慈溪易凡科服饰"
    )
    assert script.extract_nick_from_header("2小时前") is None
    assert script.extract_nick_from_header("刚刚") is None

    nick, source = script.resolve_cn_name(
        journal_actual=mask_header,
        supplier_touid="cnalichn宁波鼎哲道具有限公司",
    )
    assert (nick, source) == ("宁波鼎哲道具有限公司", "touid_suffix_verified_in_header")

    # Latin login shown verbatim in the header (prod id=2, Cixi Yifanke):
    # the suffix branch wins even without CJK.
    nick, source = script.resolve_cn_name(
        journal_actual="2 yifankezhiyi 1小时前 有的 2yifankezhiyi1小时前有的",
        supplier_touid="cnalichnyifankezhiyi",
    )
    assert (nick, source) == ("yifankezhiyi", "touid_suffix_verified_in_header")

    # Latin touid whose suffix is NOT in the header: fall back to the header token.
    nick, source = script.resolve_cn_name(
        journal_actual=shuyue_header,
        supplier_touid="cnalichnyifankezhiyi",
    )
    assert (nick, source) == ("舒月服装源头工厂", "header_token")

    # Nothing resolvable.
    nick, source = script.resolve_cn_name(
        journal_actual="58分钟前",
        supplier_touid="cnalichnyifankezhiyi",
    )
    assert (nick, source) == (None, "unresolved")


def test_repair_fix_cn_corrects_badge_digit_garbage(tmp_path: Path) -> None:
    """--fix-cn overwrites badge-digit cn values; statuses/timers untouched."""

    script = _load_script()
    journal = tmp_path / "journal.txt"
    journal.write_text(
        "\n".join(
            [
                "Oct 19 18:03:31 vds python[1]: order_automsg_supplier_mismatch "
                f"order_id=1682256862 expected={RU_MASK} "
                "actual=6 宁波鼎哲道具有限公司 58分钟前 客服评价邀请 "
                "6宁波鼎哲道具有限公司58分钟前客服评价邀请",
                "Oct 19 18:24:30 vds python[1]: order_automsg_supplier_mismatch "
                f"order_id=1682256862 expected={RU_FLOWERS} "
                "actual=兢辉辅料 5分钟前 好的",
                "Oct 19 18:31:02 vds python[1]: order_automsg_supplier_mismatch "
                "order_id=1682256862 expected=Швейная фабрика Cixi Yifanke "
                "actual=2 yifankezhiyi 1小时前 有的 2yifankezhiyi1小时前有的",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "repair.db"
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    with engine.begin() as connection:
        Base.metadata.create_all(connection)
    with Session(engine) as session:
        session.add_all(
            [
                AutoOrderJob(  # prod garbage: badge digit instead of the nick
                    telegram_user_id=1682256862,
                    order_id="5127876037025145407",
                    supplier_name=RU_MASK,
                    supplier_touid="cnalichn宁波鼎哲道具有限公司",
                    status="waiting_msg2",
                    msg1_sent_at=_utc(600),
                    attempts=1,
                    supplier_name_cn="6",
                ),
                AutoOrderJob(  # prod garbage on a latin-login row
                    telegram_user_id=1682256862,
                    order_id="5127874993035054206",
                    supplier_name="Швейная фабрика Cixi Yifanke",
                    supplier_touid="cnalichnyifankezhiyi",
                    status="waiting_msg2",
                    msg1_sent_at=_utc(590),
                    attempts=1,
                    supplier_name_cn="2",
                ),
                AutoOrderJob(  # already correct: touid suffix == journal nick
                    telegram_user_id=1682256862,
                    order_id="5127368871034009014",
                    supplier_name=RU_FLOWERS,
                    supplier_touid="cnalichn兢辉辅料",
                    status="waiting_msg2",
                    msg1_sent_at=_utc(580),
                    attempts=1,
                    supplier_name_cn="兢辉辅料",
                ),
            ]
        )
        session.commit()
    engine.dispose()

    name_map = script.build_name_mapping(journal_paths=[journal])
    summary = script.repair_database(db_path, apply=True, name_map=name_map, fix_cn=True)

    assert summary.scanned == 3
    assert [c.order_id for c in summary.corrected] == [
        "5127876037025145407",
        "5127874993035054206",
    ]
    assert summary.corrected[0].new_supplier_name_cn == "宁波鼎哲道具有限公司"
    assert summary.corrected[0].source == "touid_suffix_verified_in_header"
    assert summary.corrected[1].new_supplier_name_cn == "yifankezhiyi"
    assert summary.corrected[1].source == "touid_suffix_verified_in_header"
    assert summary.reset == []  # statuses/timers never touched by fix_cn

    jobs = _load_jobs(db_path)
    mask = jobs["5127876037025145407"]
    assert mask.supplier_name_cn == "宁波鼎哲道具有限公司"
    assert mask.status == "waiting_msg2"
    assert mask.attempts == 1
    yifanke = jobs["5127874993035054206"]
    assert yifanke.supplier_name_cn == "yifankezhiyi"
    flowers = jobs["5127368871034009014"]
    assert flowers.supplier_name_cn == "兢辉辅料"

    # Idempotent: the second run corrects nothing.
    again = script.repair_database(db_path, apply=True, name_map=name_map, fix_cn=True)
    assert again.corrected == []
    assert again.already_cn == 3


def test_main_dry_run_end_to_end(tmp_path: Path, capsys: Any) -> None:
    script = _load_script()
    journal = tmp_path / "journal.txt"
    journal.write_text(JOURNAL_TEXT, encoding="utf-8")
    db_path = tmp_path / "repair.db"
    _prepare_db(db_path)

    exit_code = script.main(["--dry-run", "--db", str(db_path), "--journal", str(journal)])
    assert exit_code == 0
    output = capsys.readouterr().out
    assert "DRY-RUN" in output
    assert "backfilled=2" in output
    assert "reset=2" in output

    # Missing pairs -> explicit exit code, no DB access.
    exit_code = script.main(["--dry-run", "--db", str(db_path)])
    assert exit_code == 2
