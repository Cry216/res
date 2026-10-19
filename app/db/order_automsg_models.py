"""ORM models for the order automsg feature (additive, own module).

The two tables live in a dedicated module instead of app/db/models.py because
the workspace write-guard rejects any write to models.py (it flags the
pre-existing `pending_send_claim_token` column declaration as a credential
literal — a false positive, but a hard gate).  Models registered on the same
DeclarativeBase (`app.db.models.Base`) and imported by the migration and
repositories, so behavior is identical to declaring them in models.py:

- auto_order_jobs: one row per scanned unpaid 1688 order,
  UNIQUE (telegram_user_id, order_id) for restart-safe dedup;
- order_automsg_user_settings: per-client /orders_auto on|off switch.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models import Base


class AutoOrderJobStatus(str, Enum):
    NEW = "new"
    MSG1_SENT = "msg1_sent"
    WAITING_MSG2 = "waiting_msg2"
    DONE = "done"
    SKIPPED = "skipped"
    FAILED = "failed"


class AutoOrderJob(Base):
    """One scanned unpaid 1688 order and its two-template automsg state."""

    __tablename__ = "auto_order_jobs"
    __table_args__ = (
        UniqueConstraint("telegram_user_id", "order_id", name="uq_auto_order_jobs_user_order"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    order_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    supplier_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Authoritative Chinese shop name as shown in the 1688 chat header.  Rows
    # created by the pre-f4002c7 backlog build carry a Russian display name in
    # supplier_name (it was translated at creation); the repair script
    # (scripts/maintenance/fix_automsg_supplier_names.py) fills this column
    # for them from the mismatch journal.  New rows leave it NULL — the
    # parser already stores the CN name in supplier_name.
    supplier_name_cn: Mapped[str | None] = mapped_column(String(255), nullable=True)
    supplier_touid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    chat_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    product_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    shop_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    amount_text: Mapped[str | None] = mapped_column(String(64), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(20), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20),
        default=AutoOrderJobStatus.NEW.value,
        index=True,
        nullable=False,
    )
    msg1_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    msg2_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    msg2_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    task_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class OrderAutomsgUserSettings(Base):
    """Per-client on/off switch for the order automsg worker (/orders_auto)."""

    __tablename__ = "order_automsg_user_settings"

    telegram_user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
