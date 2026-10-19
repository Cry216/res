"""Order automsg service tests (phase 1: scan + persist + dry-run, no sends).

The service is exercised with a fake scanner and real repository functions on
a throwaway SQLite engine; browser-facing pieces (profile identity, heavy-job
guard) run against temp directories so no real profile is touched.  Phase 1
acceptance: a scan persists found orders exactly once and nothing is sent.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.browser.order_list_1688 import OrderListReadResult
from app.db.order_automsg_models import Base
from app.db.order_automsg_repositories import (
    claim_msg1,
    claim_msg2,
    confirm_msg1,
    count_sends_today,
    get_user_settings,
    insert_found_orders,
    list_enabled_users,
    list_jobs,
    list_recent_jobs,
    mark_vanished_jobs_skipped,
    revert_msg1_failed,
    revert_msg2_failed,
    set_user_enabled,
)
from app.db.repositories import create_negotiation_task
from app.services.order_automsg_service import (
    MSG1_TEXT,
    MSG2_TEXT,
    OrderAutomsgService,
    OrderSendOutcome,
)

USER_ID = 424242
FIXTURE_PATH_NAME = "fixtures/order_list_sample.html"


class FakeScanner:
    def __init__(self, result: OrderListReadResult) -> None:
        self._result = result
        self.calls: list[int] = []

    async def read_order_list(self, *, telegram_user_id: int) -> OrderListReadResult:
        self.calls.append(telegram_user_id)
        return self._result


class FakeSender:
    def __init__(self, outcomes: list[OrderSendOutcome] | None = None) -> None:
        self.outcomes = list(outcomes or [])
        self.calls: list[dict[str, Any]] = []

    def set_outcomes(self, outcomes: list[OrderSendOutcome]) -> None:
        self.outcomes = list(outcomes)

    async def send_saved_chat_message(
        self, *, chat_url: str, telegram_user_id: int, message_text: str
    ) -> OrderSendOutcome:
        return self._record(url=chat_url, telegram_user_id=telegram_user_id, message_text=message_text)

    def _record(self, **kwargs: Any) -> OrderSendOutcome:
        self.calls.append(kwargs)
        if not self.outcomes:
            return OrderSendOutcome(success=False, final_result="no_outcome_configured")
        outcome = self.outcomes.pop(0)
        self.outcomes.append(outcome)  # repeat the last configured outcome
        return outcome


class FakeHeaderVerifier:
    def __init__(self, names: str | dict[str, str] | None = None) -> None:
        self._names = names or {}
        self.calls: list[str] = []

    async def read_active_contact_name(
        self, *, chat_url: str, telegram_user_id: int
    ) -> str | None:
        self.calls.append(chat_url)
        if isinstance(self._names, dict):
            return self._names.get(chat_url)
        return self._names


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self.sent.append({"chat_id": chat_id, "text": text})
        return True


class FakeWatchEnabler:
    def __init__(self) -> None:
        self.calls: list[dict[str, int]] = []

    async def __call__(self, *, task_id: int, telegram_user_id: int, **kwargs: Any) -> Any:
        self.calls.append({"task_id": task_id, "telegram_user_id": telegram_user_id})
        return type("WatchResult", (), {"task_id": task_id, "status": "watching"})()


def _ok_send(chat_url: str | None = "https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html") -> OrderSendOutcome:
    return OrderSendOutcome(
        success=True,
        final_result="ok",
        supplier_chat_url=chat_url,
        outgoing_message_text="sent",
    )


def _run(coro: Any) -> None:
    asyncio.run(coro)


def _service(
    tmp_path: Path,
    scanner: FakeScanner,
    sender: FakeSender | None = None,
    header_verifier: FakeHeaderVerifier | None = None,
) -> tuple[OrderAutomsgService, Any]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/svc.db")
    sender = sender or FakeSender([OrderSendOutcome(success=False, final_result="sender_not_configured")])
    header_verifier = header_verifier or FakeHeaderVerifier()
    watch_enabler = FakeWatchEnabler()

    async def _prepare() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    asyncio.run(_prepare())
    factory = async_sessionmaker(engine, expire_on_commit=False)

    def adapter(repo_func: Any) -> Any:
        async def wrapper(**kwargs: Any) -> Any:
            async with factory() as session:
                result = await repo_func(session=session, **kwargs)
                await session.commit()
                return result

        return wrapper

    service = OrderAutomsgService(
        scanner=scanner,
        sender=sender,
        header_verifier=header_verifier,
        insert_found_orders_func=adapter(insert_found_orders),
        list_enabled_users_func=adapter(list_enabled_users),
        get_user_settings_func=adapter(get_user_settings),
        list_jobs_func=adapter(list_jobs),
        claim_msg1_func=adapter(claim_msg1),
        confirm_msg1_func=adapter(confirm_msg1),
        revert_msg1_failed_func=adapter(revert_msg1_failed),
        claim_msg2_func=adapter(claim_msg2),
        revert_msg2_failed_func=adapter(revert_msg2_failed),
        count_sends_today_func=adapter(count_sends_today),
        mark_vanished_func=adapter(mark_vanished_jobs_skipped),
        create_negotiation_task_func=adapter(create_negotiation_task),
        enable_watch_func=watch_enabler,
        inter_send_pause_seconds=(0.0, 0.0),
        fixture_path=tmp_path / FIXTURE_PATH_NAME,
        archive_dir=tmp_path / "diagnostics" / "order_list",
    )
    service._watch_enabler = watch_enabler  # type: ignore[attr-defined]
    return service, engine


SYNTHETIC_HTML = (Path(__file__).parent / "fixtures" / "order_list_synthetic_sample.html").read_text(
    encoding="utf-8"
)

# Two fully structured orders (each with product + shop + CHAT links) for the
# real-send path: every candidate there is messageable through the saved-chat
# route using the chat URL carried by its order row.
TWO_OFFER_HTML = (
    "<html><body>"
    "<div class='order-card'><span>订单编号: 1111222233334441</span>"
    "<a href='https://detail.1688.com/offer/700101.html'>товар 1</a>"
    "<a href='https://shop700101.1688.com/page/window?memberId=cnalichna'>поставщик 1</a>"
    "<a href='https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html?touid=cnalichna'"
    " aria-label='поставщик 1'>чат 1</a>"
    "<span>等待买家付款</span></div>"
    "<div class='order-card'><span>订单编号: 1111222233334442</span>"
    "<a href='https://detail.1688.com/offer/700102.html'>товар 2</a>"
    "<a href='https://shop700102.1688.com/page/window?memberId=cnalichnb'>поставщик 2</a>"
    "<a href='https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html?touid=cnalichnb'"
    " aria-label='поставщик 2'>чат 2</a>"
    "<span>等待买家付款</span></div>"
    "</body></html>"
)


@pytest.fixture()
def automsg_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_ENABLED", "true")
    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "true")
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "profiles"))


async def _enable_user(engine: Any) -> None:
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        await set_user_enabled(telegram_user_id=USER_ID, enabled=True, session=session)
        await session.commit()


def test_run_once_disabled_is_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_ENABLED", "false")

    scanner = FakeScanner(OrderListReadResult(success=True, html=SYNTHETIC_HTML, final_result="ok"))
    service, engine = _service(tmp_path, scanner)

    async def scenario() -> None:
        try:
            results = await service.run_once(bot=None)
            assert results == {}
            assert scanner.calls == []
        finally:
            await engine.dispose()

    _run(scenario())


def test_cycle_skips_user_without_enabled_setting(
    tmp_path: Path, automsg_env: None
) -> None:
    scanner = FakeScanner(OrderListReadResult(success=True, html=SYNTHETIC_HTML, final_result="ok"))
    service, engine = _service(tmp_path, scanner)

    async def scenario() -> None:
        try:
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.scanned is False
            assert scanner.calls == []
        finally:
            await engine.dispose()

    _run(scenario())


def test_cycle_persists_found_orders_dry_run(
    tmp_path: Path, automsg_env: None
) -> None:
    scanner = FakeScanner(OrderListReadResult(success=True, html=SYNTHETIC_HTML, final_result="ok"))
    service, engine = _service(tmp_path, scanner)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    fixture_path = tmp_path / FIXTURE_PATH_NAME

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.scanned is True
            assert result.found_count == 2
            assert result.inserted_new == 2
            assert result.is_initial_backlog is True
            assert scanner.calls == [USER_ID]

            # Dry-run seeded the parser fixture from the scanned page HTML.
            assert fixture_path.exists()
            assert fixture_path.read_text(encoding="utf-8") == SYNTHETIC_HTML

            # A modified page does NOT overwrite the captured fixture.
            modified = SYNTHETIC_HTML.replace("若伦箱包工厂", "другой-поставщик")
            scanner._result = OrderListReadResult(success=True, html=modified, final_result="ok")
            result_again = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result_again.found_count == 2
            assert result_again.inserted_new == 0
            assert fixture_path.read_text(encoding="utf-8") == SYNTHETIC_HTML

            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                assert len(jobs) == 2
                assert all(job.status == "new" for job in jobs)
                jobs_by_id = {job.order_id: job for job in jobs}
                assert jobs_by_id["1234567890123456"].supplier_name == "若伦箱包工厂"
                # aria-only row: order id + status, supplier fields may be empty
                assert jobs_by_id["9876543210987654"].supplier_name is None
        finally:
            await engine.dispose()

    _run(scenario())


def test_login_required_and_scan_failure_do_not_persist(
    tmp_path: Path, automsg_env: None
) -> None:
    async def cycle_and_fetch(service: OrderAutomsgService, engine: Any) -> tuple[Any, list[Any]]:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
        async with factory() as session:
            jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
            return result, jobs

    login_scanner = FakeScanner(
        OrderListReadResult(success=False, final_result="login_required", login_required=True)
    )
    failed_scanner = FakeScanner(
        OrderListReadResult(success=False, final_result="browser_start_failed", error="boom")
    )
    login_service, login_engine = _service(tmp_path, login_scanner)
    failed_service, failed_engine = _service(tmp_path, failed_scanner)

    async def scenario() -> None:
        try:
            await _enable_user(login_engine)
            await _enable_user(failed_engine)
            result, jobs = await cycle_and_fetch(login_service, login_engine)
            assert result.login_required is True
            assert jobs == []

            result, jobs = await cycle_and_fetch(failed_service, failed_engine)
            assert result.scanned is False
            assert result.error == "boom"
            assert jobs == []
        finally:
            await login_engine.dispose()
            await failed_engine.dispose()

    _run(scenario())





def test_dry_run_never_calls_sender(
    tmp_path: Path, automsg_env: None
) -> None:
    scanner = FakeScanner(OrderListReadResult(success=True, html=SYNTHETIC_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    service, engine = _service(tmp_path, scanner, sender)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg1_dry_run_count == 2
            assert sender.calls == []  # dry-run must not compose or send anything

            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                assert all(job.status == "new" for job in jobs)  # no status flips in dry-run
                assert all(job.msg1_sent_at is None for job in jobs)
        finally:
            await engine.dispose()

    _run(scenario())


def test_real_send_marks_waiting_msg2_and_does_not_resend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    service, engine = _service(tmp_path, scanner, sender)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg1_sent == 2
            assert result.msg1_failed == 0
            assert len(sender.calls) == 2
            assert all(call["message_text"] == MSG1_TEXT for call in sender.calls)
            # MSG1 goes through the saved-chat path with the chat URL from
            # the order row (no composer is opened from the product page).
            assert all(
                str(call["url"]).startswith("https://air.1688.com/app/ctf-page/def_cbu_web_im/")
                for call in sender.calls
            )

            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                assert all(job.status == "waiting_msg2" for job in jobs)
                assert all(job.msg1_sent_at is not None for job in jobs)
                assert all(job.msg2_due_at is not None for job in jobs)
                assert all(job.chat_url for job in jobs)

            # Repeat cycle: nothing new to send, sender not called again.
            result_again = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result_again.msg1_sent == 0
            assert result_again.msg1_attempted == 0
            assert len(sender.calls) == 2
        finally:
            await engine.dispose()

    _run(scenario())


def test_real_send_failure_retries_then_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender(
        [OrderSendOutcome(success=False, final_result="chat_open_failed", error="chat_open_failed")]
    )
    service, engine = _service(tmp_path, scanner, sender)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            first = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert first.msg1_failed == 2
            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                assert all(job.status == "new" for job in jobs)  # back to new for retry
                assert all(job.attempts == 1 for job in jobs)

            sender.set_outcomes([_ok_send()])
            second = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert second.msg1_sent == 2
            assert len(sender.calls) == 4  # 2 failed + 2 successful
        finally:
            await engine.dispose()

    _run(scenario())


def test_real_send_failure_after_max_attempts_marks_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([OrderSendOutcome(success=False, final_result="send_not_verified")])
    service, engine = _service(tmp_path, scanner, sender)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            for expected_attempts in (1, 2, 3):
                await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
                async with factory() as session:
                    jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                    assert all(job.attempts == expected_attempts for job in jobs)
                    expected_status = "new" if expected_attempts < 3 else "failed"
                    assert all(job.status == expected_status for job in jobs)
            # 3 attempts each; 4th cycle must not send anything anymore.
            calls_before = len(sender.calls)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg1_attempted == 0
            assert len(sender.calls) == calls_before
        finally:
            await engine.dispose()

    _run(scenario())


def test_daily_cap_limits_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    monkeypatch.setenv("ORDER_DAILY_CAP", "1")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    service, engine = _service(tmp_path, scanner, sender)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg1_sent == 1
            assert result.daily_budget_left == 0
            assert len(sender.calls) == 1
            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                statuses = sorted(job.status for job in jobs)
                assert statuses == ["new", "waiting_msg2"]
        finally:
            await engine.dispose()

    _run(scenario())


def test_cycle_cap_limits_sends_per_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    monkeypatch.setenv("ORDER_MAX_PER_CYCLE", "1")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    service, engine = _service(tmp_path, scanner, sender)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg1_sent == 1
            assert len(sender.calls) == 1
            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                statuses = sorted(job.status for job in jobs)
                assert statuses == ["new", "waiting_msg2"]
        finally:
            await engine.dispose()

    _run(scenario())


def test_order_without_chat_url_is_marked_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    # The aria-only order in the synthetic fixture has no supplier cell, hence
    # no chat link — the saved-chat path cannot be used, so nothing is sent.
    aria_only_html = (
        "<html><body><div><span aria-label='订单号 5555666677778888'>订单信息</span>"
        "<span>等待买家付款</span></div></body></html>"
    )
    scanner = FakeScanner(OrderListReadResult(success=True, html=aria_only_html, final_result="ok"))
    sender = FakeSender([_ok_send()])
    service, engine = _service(tmp_path, scanner, sender)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg1_failed == 1
            assert sender.calls == []
            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                assert len(jobs) == 1
                assert jobs[0].status == "failed"
                assert jobs[0].last_error == "no_chat_url"
        finally:
            await engine.dispose()

    _run(scenario())


def test_scanner_resolved_chat_urls_fill_missing_row_links(
    tmp_path: Path, automsg_env: None
) -> None:
    """Chat URLs from the scanner's click fallback are persisted on the jobs."""

    resolved_url = (
        "https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html?touid=cnalichnb"
    )
    html = TWO_OFFER_HTML.replace(
        "<a href='https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html"
        "?touid=cnalichnb' aria-label='поставщик 2'>чат 2</a>",
        "",
    )
    assert "cnalichnb' aria" not in html  # card 2 has no chat href anymore
    scanner = FakeScanner(
        OrderListReadResult(
            success=True,
            html=html,
            final_result="ok",
            resolved_chat_urls={"1111222233334442": resolved_url},
        )
    )
    service, engine = _service(tmp_path, scanner)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.scanned is True
            assert result.found_count == 2
            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                by_id = {job.order_id: job for job in jobs}
                assert by_id["1111222233334441"].chat_url and "touid=cnalichna" in by_id[
                    "1111222233334441"
                ].chat_url
                # The click fallback resolved card 2's chat URL in the scanner.
                assert by_id["1111222233334442"].chat_url == resolved_url
        finally:
            await engine.dispose()

    _run(scenario())


def test_apply_resolved_chat_urls_fills_only_missing() -> None:
    from app.services.order_automsg_service import _apply_resolved_chat_urls
    from app.services.order_list_parser import ParsedOrderRow

    rows = [
        ParsedOrderRow(order_id="1111222233334441"),
        ParsedOrderRow(order_id="1111222233334442", chat_url="keep-me"),
    ]
    filled = _apply_resolved_chat_urls(rows, {"1111222233334441": "url-a"})
    assert filled[0].chat_url == "url-a"
    assert filled[1].chat_url == "keep-me"
    # No resolved map -> rows returned untouched.
    again = _apply_resolved_chat_urls(rows, {})
    assert again == rows


def test_parser_empty_page_marks_parse_failed(
    tmp_path: Path, automsg_env: None
) -> None:
    scanner = FakeScanner(
        OrderListReadResult(success=True, html="<html><body>пусто</body></html>", final_result="ok")
    )
    service, engine = _service(tmp_path, scanner)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.parse_failed is True
            assert result.found_count == 0
            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                assert jobs == []
        finally:
            await engine.dispose()

    _run(scenario())


async def _make_msg2_due(engine: Any) -> None:
    """Force every waiting_msg2 job due (simulates 60+ minutes elapsed)."""

    from datetime import datetime, timedelta, timezone

    from sqlalchemy import update

    from app.db.order_automsg_models import AutoOrderJob

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        await session.execute(
            update(AutoOrderJob).values(
                msg2_due_at=datetime.now(timezone.utc) - timedelta(minutes=1)
            )
        )
        await session.commit()


def test_msg2_sent_after_due_and_not_resent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    chat_a = "https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html?talkA=1"
    chat_b = "https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html?talkB=2"
    sender = FakeSender([_ok_send(chat_url=chat_a), _ok_send(chat_url=chat_b)])
    verifier = FakeHeaderVerifier({chat_a: "поставщик 1", chat_b: "поставщик 2"})
    service, engine = _service(tmp_path, scanner, sender, verifier)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            first = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert first.msg1_sent == 2
            assert first.msg2_sent == 0  # not due yet

            # Point the verifier at each job's actual chat -> expected supplier.
            factory_now = async_sessionmaker(engine, expire_on_commit=False)
            async with factory_now() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                verifier._names = {job.chat_url: job.supplier_name for job in jobs}  # type: ignore[attr-defined]

            await _make_msg2_due(engine)
            second = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert second.msg2_sent == 2
            assert len(sender.calls) == 4
            assert all(call["message_text"] == MSG2_TEXT for call in sender.calls[2:])
            assert verifier.calls  # header checked before MSG2

            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                assert all(job.status == "done" for job in jobs)
                assert all(job.msg2_sent_at is not None for job in jobs)

            # Restart / repeated cycle: done jobs are never re-sent.
            third = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert third.msg2_attempted == 0
            assert len(sender.calls) == 4
        finally:
            await engine.dispose()

    _run(scenario())


def test_msg2_not_sent_before_due(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    service, engine = _service(tmp_path, scanner, sender)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            again = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert again.msg2_attempted == 0
            assert len(sender.calls) == 2  # only the two MSG1 sends
        finally:
            await engine.dispose()

    _run(scenario())


def test_paid_order_is_skipped_and_msg2_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    service, engine = _service(tmp_path, scanner, sender)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            await _make_msg2_due(engine)

            # One order left the unpaid list (paid); the other is still there.
            paid_html = TWO_OFFER_HTML.replace("1111222233334441", "1111222233334443")
            paid_html = paid_html.replace("offer/700101.html", "offer/700103.html")
            scanner._result = OrderListReadResult(success=True, html=paid_html, final_result="ok")

            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.skipped_count == 1
            assert result.msg2_sent == 1

            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                by_id = {job.order_id: job for job in jobs}
                assert by_id["1111222233334441"].status == "skipped"
                assert by_id["1111222233334441"].msg2_sent_at is None
                assert by_id["1111222233334442"].status == "done"
        finally:
            await engine.dispose()

    _run(scenario())


def test_supplier_name_mismatch_blocks_msg2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    verifier = FakeHeaderVerifier("совсем другой поставщик")
    service, engine = _service(tmp_path, scanner, sender, verifier)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            await _make_msg2_due(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg2_sent == 0
            assert result.msg2_failed == 2
            assert len(sender.calls) == 2  # MSG1 only; MSG2 blocked

            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                assert all(job.status == "failed" for job in jobs)
                assert all(job.last_error == "supplier_name_mismatch" for job in jobs)
        finally:
            await engine.dispose()

    _run(scenario())


async def _set_job_supplier_names(engine: Any, **fields: Any) -> None:
    """Rewrite supplier identity columns of every job (legacy-row simulation)."""

    from sqlalchemy import update

    from app.db.order_automsg_models import AutoOrderJob

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        await session.execute(update(AutoOrderJob).values(**fields))
        await session.commit()


def test_msg2_matches_supplier_name_cn_on_legacy_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    """Pre-f4002c7 rows carry a RU supplier_name; supplier_name_cn decides.

    Prod incident 19.10: every legacy job hard-failed as
    supplier_name_mismatch because only supplier_name (RU translation) was
    compared with the CN chat header.  With supplier_name_cn backfilled, MSG2
    goes out; the touid suffix (a/b) deliberately does NOT match the header,
    so only the CN column can carry the match.
    """

    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    verifier = FakeHeaderVerifier("宁波鼎哲道具有限公司")
    service, engine = _service(tmp_path, scanner, sender, verifier)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            await _set_job_supplier_names(
                engine,
                supplier_name="Нинбо Динчжэ Электронная Коммерция Лтд.",
                supplier_name_cn="宁波鼎哲道具有限公司",
            )
            await _make_msg2_due(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg2_sent == 2
            assert result.msg2_failed == 0

            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                assert all(job.status == "done" for job in jobs)
                assert all(job.last_error is None for job in jobs)
        finally:
            await engine.dispose()

    _run(scenario())


def test_msg2_matches_touid_suffix_when_cn_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    """Without supplier_name_cn the touid suffix (cnalichn<nick>) still matches."""

    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    verifier = FakeHeaderVerifier("宁波鼎哲道具有限公司")
    service, engine = _service(tmp_path, scanner, sender, verifier)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            await _set_job_supplier_names(
                engine,
                supplier_name="Нинбо Динчжэ Электронная Коммерция Лтд.",
                supplier_name_cn=None,
                supplier_touid="cnalichn宁波鼎哲道具有限公司",
            )
            await _make_msg2_due(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg2_sent == 2
            assert result.msg2_failed == 0
        finally:
            await engine.dispose()

    _run(scenario())


def test_supplier_mismatch_log_reports_order_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    automsg_env: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The mismatch journal line carries the real order_id (not telegram_user_id)."""

    import logging as logging_module
    import re as re_module

    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    verifier = FakeHeaderVerifier("совсем другой поставщик")
    service, engine = _service(tmp_path, scanner, sender, verifier)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            await _make_msg2_due(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg2_sent == 0
            assert result.msg2_failed == 2
        finally:
            await engine.dispose()

    with caplog.at_level(logging_module.WARNING, logger="app.services.order_automsg_service"):
        _run(scenario())

    records = [
        record
        for record in caplog.records
        if "order_automsg_supplier_mismatch" in record.getMessage()
    ]
    assert records, "expected supplier_mismatch journal lines"
    reported_orders: set[str] = set()
    for record in records:
        match = re_module.search(r"order_id=(\S+)", record.getMessage())
        assert match is not None
        reported_orders.add(match.group(1))
    assert reported_orders == {"1111222233334441", "1111222233334442"}
    assert str(USER_ID) not in reported_orders


def test_client_notifications_on_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    bot = FakeBot()
    service, engine = _service(tmp_path, scanner, sender)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=bot)
            assert any("(1/2)" in message["text"] for message in bot.sent)
            await _make_msg2_due(engine)
            await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=bot)
            assert any("(2/2)" in message["text"] for message in bot.sent)
            assert all(message["chat_id"] == USER_ID for message in bot.sent)
        finally:
            await engine.dispose()

    _run(scenario())


def test_task_and_watch_created_after_msg1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    """Opt-in mode (ORDER_AUTOMSG_WATCH_ENABLED=true): task + watcher attached."""

    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    monkeypatch.setenv("ORDER_AUTOMSG_WATCH_ENABLED", "true")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    service, engine = _service(tmp_path, scanner, sender)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg1_sent == 2
            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                assert all(job.task_id is not None for job in jobs)

                from sqlalchemy import select

                from app.db.models import NegotiationTask

                tasks = list((await session.execute(select(NegotiationTask))).scalars())
                assert len(tasks) == 2
                assert all(task.supplier_chat_url for task in tasks)
                assert all(task.sent_message_zh == MSG1_TEXT for task in tasks)
                assert all(task.status == "sent" for task in tasks)

            watch_calls = service._watch_enabler.calls  # type: ignore[attr-defined]
            assert len(watch_calls) == 2
            assert {call["task_id"] for call in watch_calls} == {job.task_id for job in jobs}
        finally:
            await engine.dispose()

    _run(scenario())


def test_watch_disabled_by_default_client_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    """Client spec 20.10: only MSG1 + MSG2 — no tasks, no watcher, no drafts.

    MSG2 must still send (it never depended on the negotiation task), and the
    job rows keep task_id=NULL.
    """

    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    service, engine = _service(tmp_path, scanner, sender)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            first = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert first.msg1_sent == 2
            await _make_msg2_due(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg1_sent == 0  # MSG1 already delivered in the first cycle
            assert result.msg2_sent == 2

            async with factory() as session:
                jobs = await list_recent_jobs(telegram_user_id=USER_ID, limit=10, session=session)
                assert all(job.task_id is None for job in jobs)
                assert all(job.status == "done" for job in jobs)
            assert service._watch_enabler.calls == []  # type: ignore[attr-defined]
        finally:
            await engine.dispose()

    _run(scenario())


def test_dry_run_does_not_create_tasks_or_notify(
    tmp_path: Path, automsg_env: None
) -> None:
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    bot = FakeBot()
    service, engine = _service(tmp_path, scanner, sender)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=bot)
            assert result.msg1_dry_run_count == 2
            assert sender.calls == []
            assert bot.sent == []
            assert service._watch_enabler.calls == []  # type: ignore[attr-defined]
        finally:
            await engine.dispose()

    _run(scenario())


def test_inter_supplier_pause_between_different_suppliers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    pause_service = OrderAutomsgService(
        scanner=FakeScanner(OrderListReadResult(success=True)),
        sender=FakeSender(),
        inter_send_pause_seconds=(5.0, 10.0),
        random_func=type("R", (), {"uniform": staticmethod(lambda lo, hi: 7.5)})(),
        fixture_path=tmp_path / FIXTURE_PATH_NAME,
        archive_dir=tmp_path / "diagnostics" / "order_list",
    )

    async def scenario() -> None:
        pauses: list[float] = []

        async def fake_sleep(delay: float) -> None:
            pauses.append(delay)

        monkeypatch.setattr(
            "app.services.order_automsg_service.asyncio.sleep", fake_sleep
        )
        pause_state: dict[str, str | None] = {"last_supplier_key": None}
        from types import SimpleNamespace

        await pause_service._pause_before_send(
            pause_state, SimpleNamespace(supplier_name="A"), "msg1"
        )
        assert pauses == []  # first send: no pause
        await pause_service._pause_before_send(
            pause_state, SimpleNamespace(supplier_name="B"), "msg1"
        )
        assert pauses == [7.5]  # different supplier -> 5..10s random pause
        await pause_service._pause_before_send(
            pause_state, SimpleNamespace(supplier_name="B"), "msg2"
        )
        assert len(pauses) == 1  # same supplier -> no pause

    _run(scenario())


def test_quiet_hours_defer_client_notifications_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    monkeypatch.setenv("ORDER_QUIET_HOURS", "0-23")  # always quiet
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])
    bot = FakeBot()
    service, engine = _service(tmp_path, scanner, sender)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=bot)
            assert result.msg1_sent == 2  # sends continue during quiet hours
            assert bot.sent == []  # client pushes are muted
        finally:
            await engine.dispose()

    _run(scenario())


def test_parse_order_quiet_hours() -> None:
    from app.core.order_flags import parse_order_quiet_hours

    assert parse_order_quiet_hours("") is None
    assert parse_order_quiet_hours(None) is None
    assert parse_order_quiet_hours("  ") is None
    assert parse_order_quiet_hours("23-8") == (23, 8)
    assert parse_order_quiet_hours("1 - 7") == (1, 7)
    assert parse_order_quiet_hours("25-3") is None
    assert parse_order_quiet_hours("8-8") is None
    assert parse_order_quiet_hours("abc") is None


def test_negotiation_task_chat_url_carries_offer_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    """The task's supplier_chat_url pins the offerId the reply watcher needs.

    The saved-chat send returns the browser URL without an offer id; the task
    must still carry the row's product offer (wrong_offer_id otherwise).
    """

    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    monkeypatch.setenv("ORDER_AUTOMSG_WATCH_ENABLED", "true")
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send()])  # browser URL without offerId
    service, engine = _service(tmp_path, scanner, sender)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg1_sent == 2
            async with factory() as session:
                from sqlalchemy import select

                from app.db.models import NegotiationTask

                tasks = list((await session.execute(select(NegotiationTask))).scalars())
                assert len(tasks) == 2
                urls_by_product = {task.product_url: task.supplier_chat_url for task in tasks}
                assert urls_by_product["https://detail.1688.com/offer/700101.html"] == (
                    "https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html?offerId=700101"
                )
                assert urls_by_product["https://detail.1688.com/offer/700102.html"] == (
                    "https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html?offerId=700102"
                )
        finally:
            await engine.dispose()

    _run(scenario())


def test_negotiation_task_chat_url_keeps_existing_offer_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automsg_env: None
) -> None:
    """A chat URL that already pins an offerId is stored byte-identical."""

    monkeypatch.setenv("ORDER_AUTOMSG_DRY_RUN", "false")
    monkeypatch.setenv("ORDER_AUTOMSG_WATCH_ENABLED", "true")
    pinned_url = "https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html?offerId=700999"
    scanner = FakeScanner(OrderListReadResult(success=True, html=TWO_OFFER_HTML, final_result="ok"))
    sender = FakeSender([_ok_send(chat_url=pinned_url)])
    service, engine = _service(tmp_path, scanner, sender)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def scenario() -> None:
        try:
            await _enable_user(engine)
            result = await service.run_cycle_for_user(telegram_user_id=USER_ID, bot=None)
            assert result.msg1_sent == 2
            async with factory() as session:
                from sqlalchemy import select

                from app.db.models import NegotiationTask

                tasks = list((await session.execute(select(NegotiationTask))).scalars())
                assert len(tasks) == 2
                assert all(task.supplier_chat_url == pinned_url for task in tasks)
        finally:
            await engine.dispose()

    _run(scenario())


def test_fix_automsg_chat_urls_repair_is_idempotent(tmp_path: Path) -> None:
    """The one-shot auto_order_jobs repair appends the missing offerId once."""

    import importlib.util
    import sys

    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from app.db.order_automsg_models import AutoOrderJob, Base

    script_path = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "maintenance"
        / "fix_automsg_chat_urls.py"
    )
    spec = importlib.util.spec_from_file_location("fix_automsg_chat_urls", script_path)
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    # dataclasses (from __future__ import annotations) resolve their string
    # annotations through sys.modules at class creation time.
    sys.modules[spec.name] = script
    spec.loader.exec_module(script)

    db_path = tmp_path / "repair.db"
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    with engine.begin() as connection:
        Base.metadata.create_all(connection)
    chat_plain = "https://air.1688.com/app/x/def_cbu_web_im/index.html?touid=cnalichna"
    chat_pinned = "https://air.1688.com/app/x/def_cbu_web_im/index.html?offerId=700102"
    chat_no_offer = "https://air.1688.com/app/x/def_cbu_web_im/index.html?touid=cnalichnc"
    with Session(engine) as session:
        session.add_all(
            [
                AutoOrderJob(  # missing offerId -> must be repaired
                    telegram_user_id=1,
                    order_id="111",
                    chat_url=chat_plain,
                    product_url="https://detail.1688.com/offer/700101.html",
                ),
                AutoOrderJob(  # already pinned -> untouched
                    telegram_user_id=1,
                    order_id="222",
                    chat_url=chat_pinned,
                    product_url="https://detail.1688.com/offer/700102.html",
                ),
                AutoOrderJob(  # no offer in product_url -> untouched
                    telegram_user_id=1,
                    order_id="333",
                    chat_url=chat_no_offer,
                    product_url=None,
                ),
                AutoOrderJob(  # no chat_url -> nothing to repair
                    telegram_user_id=1,
                    order_id="444",
                    chat_url=None,
                    product_url="https://detail.1688.com/offer/700104.html",
                ),
            ]
        )
        session.commit()

    def stored_chat_urls() -> dict[str, str | None]:
        with Session(engine) as session:
            return {
                row.order_id: row.chat_url
                for row in session.execute(select(AutoOrderJob)).scalars()
            }

    # Dry-run reports the same single change but writes nothing.
    preview = script.repair_database(db_path, apply=False)
    assert [change.job_id for change in preview.changed] == [1]
    assert preview.changed[0].new_chat_url == chat_plain + "&offerId=700101"
    assert stored_chat_urls()["111"] == chat_plain

    # Apply: exactly one row changed, the repaired URL pins the offer.
    applied = script.repair_database(db_path, apply=True)
    assert [change.job_id for change in applied.changed] == [1]
    assert applied.already_pinned == 1
    assert applied.no_offer_in_product_url == 1
    assert applied.no_chat_url == 1
    assert stored_chat_urls()["111"] == chat_plain + "&offerId=700101"

    # Idempotent: a second apply pass changes nothing.
    again = script.repair_database(db_path, apply=True)
    assert again.changed == []
    assert again.already_pinned == 2  # job 222 pinned from the start, job 111 after repair
    assert stored_chat_urls() == {
        "111": chat_plain + "&offerId=700101",
        "222": chat_pinned,
        "333": chat_no_offer,
        "444": None,
    }
    engine.dispose()
