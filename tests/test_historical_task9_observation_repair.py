from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import Base, NegotiationTaskStatus
from app.db.repositories import (
    create_negotiation_task,
    get_negotiation_memory,
    save_negotiation_memory,
)
from app.domain.negotiation_memory import NegotiationEvidence, NegotiationMemory, NegotiationObservation
from app.services.historical_task9_observation_repair_service import (
    EXPECTED_OBSERVATION_IDS,
    EXPECTED_SOURCE_MESSAGE_HASH,
    EXPECTED_SOURCE_SCOPE,
    EXPECTED_SOURCE_SNAPSHOT_ID,
    REPAIR_REASON,
    HistoricalObservationRepairInvariantError,
    repair_task9_historical_reader_pollution,
)


async def _create_task9_memory(Session, *, malformed_target: bool = False) -> None:
    async with Session() as session:
        for _ in range(9):
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/123.html",
                conditions="20 pairs, shipping time",
                sent_message_zh="请确认20双的发货时间。",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
        assert task.task_id == 9

        buyer = NegotiationObservation(
            observation_id="buyer-question",
            actor="buyer",
            origin="sent_buyer_question",
            raw_text="请确认20双的发货时间。",
            normalized_text="请确认20双的发货时间。",
            source_scope=EXPECTED_SOURCE_SCOPE,
        )
        supplier = NegotiationObservation(
            observation_id="real-supplier-reply",
            actor="supplier",
            origin="supplier_reply",
            raw_text="48小时",
            normalized_text="48小时",
            source_scope=EXPECTED_SOURCE_SCOPE,
            source_message_hash="real-supplier-reply",
        )
        stale = [
            NegotiationObservation(
                observation_id=observation_id,
                actor="supplier",
                origin="supplier_reply",
                raw_text=f"unsupported placeholder {index}",
                normalized_text=f"unsupported placeholder {index}",
                source_kind="browser_chat_reader",
                source_scope=EXPECTED_SOURCE_SCOPE,
                source_trust="owner_validated_conversation_snapshot",
                source_message_hash=EXPECTED_SOURCE_MESSAGE_HASH,
                source_snapshot_id=EXPECTED_SOURCE_SNAPSHOT_ID,
                order=100 + index,
            )
            for index, observation_id in enumerate(sorted(EXPECTED_OBSERVATION_IDS), start=1)
        ]
        if malformed_target:
            stale[0] = replace(stale[0], source_snapshot_id="wrong-snapshot")

        duplicate_evidence = NegotiationEvidence(
            value={"maximum_hours": 24},
            source="historical_supplier",
            text="48小时",
            confidence=0.94,
        )
        memory = NegotiationMemory(
            schema_version=2,
            task_id=9,
            revision=3,
            observations=[stale[2], supplier, stale[0], buyer, stale[1]],
            lead_time={"maximum_hours": 24},
            unanswered_fields=["unit_price", "lead_time", "currency"],
            evidence={"lead_time": [duplicate_evidence, duplicate_evidence]},
            confidence={"lead_time": 0.94},
            risks=["existing canonical risk"],
            negotiation_status="awaiting_supplier",
            recommendation="wait",
            recommendation_reason="existing canonical recommendation",
        )
        await save_negotiation_memory(task_id=9, memory=memory, session=session)
        await session.commit()


def test_task9_historical_repair_dry_run_apply_and_idempotence(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/repair.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await _create_task9_memory(Session)

        async with Session() as session:
            before = await get_negotiation_memory(task_id=9, session=session)
            assert before is not None
            dry_run = await repair_task9_historical_reader_pollution(apply=False, session=session)
            after_dry_run = await get_negotiation_memory(task_id=9, session=session)
            assert dry_run.status == "dry_run"
            assert dry_run.mutation_count == 0
            assert dry_run.semantic_changed is False
            assert dry_run.revision_after == before.revision
            assert after_dry_run is not None and after_dry_run.to_dict() == before.to_dict()
            await session.rollback()

        async with Session() as session:
            applied = await repair_task9_historical_reader_pollution(apply=True, session=session)
            assert applied.status == "repaired"
            assert applied.mutation_count == 3
            assert applied.semantic_changed is False
            assert applied.revision_after == applied.revision_before
            await session.commit()

        async with Session() as session:
            repaired = await get_negotiation_memory(task_id=9, session=session)
            assert repaired is not None
            targets = [
                item for item in repaired.observations if item.observation_id in EXPECTED_OBSERVATION_IDS
            ]
            assert len(targets) == 3
            assert all(item.validity == "invalidated" for item in targets)
            assert all(item.invalidated_reason == REPAIR_REASON for item in targets)
            assert all(item.invalidated_by_snapshot_id is None for item in targets)
            expected_payload = before.to_dict()
            for item in expected_payload["observations"]:
                if item["id"] in EXPECTED_OBSERVATION_IDS:
                    item["validity"] = "invalidated"
                    item["invalidated_reason"] = REPAIR_REASON
                    item["invalidated_by_snapshot_id"] = None
            assert repaired.to_dict() == expected_payload
            assert repaired.revision == before.revision
            assert repaired.requirements == before.requirements
            assert repaired.supplier_facts == before.supplier_facts
            assert repaired.state_conflicts == before.state_conflicts
            assert repaired.risks == before.risks
            assert repaired.negotiation_status == before.negotiation_status
            assert repaired.recommendation == before.recommendation
            assert repaired.recommendation_reason == before.recommendation_reason
            assert repaired.pending_draft == before.pending_draft
            assert repaired.evidence == before.evidence
            assert repaired.unanswered_fields == before.unanswered_fields
            assert [item.observation_id for item in repaired.observations] == [
                item.observation_id for item in before.observations
            ]
            repaired_payload = repaired.to_dict()
            repeated = await repair_task9_historical_reader_pollution(apply=True, session=session)
            assert repeated.status == "already_repaired"
            assert repeated.mutation_count == 0
            assert repeated.revision_before == repaired.revision
            assert repaired.to_dict() == repaired_payload
            await session.rollback()
        await engine.dispose()

    asyncio.run(run())


def test_task9_historical_repair_fails_closed_when_any_target_is_not_active(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/repair_validity.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await _create_task9_memory(Session)

        async with Session() as session:
            memory = await get_negotiation_memory(task_id=9, session=session)
            assert memory is not None
            target_id = next(iter(EXPECTED_OBSERVATION_IDS))
            mutated = replace(
                memory,
                observations=[
                    replace(item, validity="superseded") if item.observation_id == target_id else item
                    for item in memory.observations
                ],
            )
            await save_negotiation_memory(task_id=9, memory=mutated, session=session)
            await session.commit()

        async with Session() as session:
            before = await get_negotiation_memory(task_id=9, session=session)
            assert before is not None
            with pytest.raises(HistoricalObservationRepairInvariantError, match="target_validity_mismatch"):
                await repair_task9_historical_reader_pollution(apply=True, session=session)
            after = await get_negotiation_memory(task_id=9, session=session)
            assert after is not None and after.to_dict() == before.to_dict()
            await session.rollback()
        await engine.dispose()

    asyncio.run(run())


def test_task9_historical_repair_fails_closed_for_any_identity_mismatch(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/repair_mismatch.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await _create_task9_memory(Session, malformed_target=True)

        async with Session() as session:
            before = await get_negotiation_memory(task_id=9, session=session)
            assert before is not None
            with pytest.raises(HistoricalObservationRepairInvariantError, match="target_identity_mismatch"):
                await repair_task9_historical_reader_pollution(apply=True, session=session)
            after = await get_negotiation_memory(task_id=9, session=session)
            assert after is not None and after.to_dict() == before.to_dict()
            await session.rollback()
        await engine.dispose()

    asyncio.run(run())
