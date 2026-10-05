from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, JSON, String, Text, UniqueConstraint, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class NegotiationTaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SENT = "sent"
    NEEDS_REVIEW = "needs_review"
    FAILED = "failed"

    # Legacy values kept so older autonomous-negotiation code can still import
    # and compare the names it already uses.
    IN_PROGRESS = "IN_PROGRESS"
    PERFECT_MATCH = "PERFECT_MATCH"


class User1688AuthStatus(str, Enum):
    NOT_CONNECTED = "not_connected"
    AUTH_LINK_PENDING = "auth_link_pending"
    WAITING_FOR_LOGIN = "waiting_for_login"
    CONNECTED = "connected"
    REAUTH_REQUIRED = "reauth_required"
    EXPIRED = "expired"
    FAILED = "failed"
    DISCONNECTED = "disconnected"


class User1688AuthSessionStatus(str, Enum):
    CREATED = "created"
    WAITING_FOR_LOGIN = "waiting_for_login"
    CONNECTED = "connected"
    EXPIRED = "expired"
    REVOKED = "revoked"
    FAILED = "failed"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True, nullable=False)
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    negotiation_autonomy_mode: Mapped[str] = mapped_column(String(20), default="manual", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    analyses: Mapped[list["Analysis"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    search_jobs: Mapped[list["ProductSearchJob"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    api_usage: Mapped[list["ApiUsage"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    feedback: Mapped[list["Feedback"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    supplier_conversations: Mapped[list["SupplierConversationMessage"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    supplier_chats: Mapped[list["SupplierChat"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )


class User1688Session(Base):
    __tablename__ = "user_1688_sessions"
    __table_args__ = (
        UniqueConstraint("telegram_user_id", name="uq_user_1688_sessions_telegram_user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    profile_dir: Mapped[str] = mapped_column(String(512), nullable=False)
    auth_status: Mapped[str] = mapped_column(
        String(50),
        default=User1688AuthStatus.NOT_CONNECTED.value,
        nullable=False,
    )
    auth_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    auth_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_auth_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class User1688AuthSession(Base):
    __tablename__ = "user_1688_auth_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    public_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    profile_dir: Mapped[str] = mapped_column(String(512), nullable=False)
    status: Mapped[str] = mapped_column(
        String(50),
        default=User1688AuthSessionStatus.CREATED.value,
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class Analysis(Base):
    __tablename__ = "analyses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    kaspi_url: Mapped[str] = mapped_column(Text, nullable=False)
    kaspi_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    kaspi_price_kzt: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kaspi_image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    category: Mapped[str | None] = mapped_column(String(255), nullable=True)
    availability: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="completed", nullable=False)
    verdict: Mapped[str | None] = mapped_column(String(255), nullable=True)
    margin_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    user: Mapped[User] = relationship(back_populates="analyses")
    candidates: Mapped[list["Candidate"]] = relationship(back_populates="analysis", cascade="all, delete-orphan")


class Candidate(Base):
    __tablename__ = "candidates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    analysis_id: Mapped[int] = mapped_column(ForeignKey("analyses.id"), index=True, nullable=False)
    marketplace: Mapped[str] = mapped_column(String(100), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    price: Mapped[str | None] = mapped_column(String(100), nullable=True)
    product_url: Mapped[str] = mapped_column(Text, nullable=False)
    image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    similarity_score: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    analysis: Mapped[Analysis] = relationship(back_populates="candidates")


class ProductSearchJob(Base):
    __tablename__ = "search_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(50), default="pending", nullable=False)
    input_type: Mapped[str] = mapped_column(String(50), nullable=False)
    input_value: Mapped[str] = mapped_column(Text, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="search_jobs")
    results: Mapped[list["ProductSearchResultRecord"]] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
    )
    api_usage: Mapped[list["ApiUsage"]] = relationship(back_populates="job", cascade="all, delete-orphan")
    feedback: Mapped[list["Feedback"]] = relationship(back_populates="job", cascade="all, delete-orphan")


class ProductSearchResultRecord(Base):
    __tablename__ = "search_results"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("search_jobs.id"), index=True, nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    is_top: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    source: Mapped[str] = mapped_column(String(100), nullable=False)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    product_url: Mapped[str] = mapped_column(Text, nullable=False)
    image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    price: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(20), nullable=True)
    similarity_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    business_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    risk_flags: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    candidate_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    job: Mapped[ProductSearchJob] = relationship(back_populates="results")


class ApiUsage(Base):
    __tablename__ = "api_usage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("search_jobs.id"), index=True, nullable=True)
    provider_name: Mapped[str] = mapped_column(String(100), nullable=False)
    operation: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(String(50), nullable=False)
    call_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    user: Mapped[User] = relationship(back_populates="api_usage")
    job: Mapped[ProductSearchJob | None] = relationship(back_populates="api_usage")


class Feedback(Base):
    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("search_jobs.id"), index=True, nullable=True)
    product_url: Mapped[str] = mapped_column(Text, nullable=False)
    feedback_type: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    user: Mapped[User] = relationship(back_populates="feedback")
    job: Mapped[ProductSearchJob | None] = relationship(back_populates="feedback")


class SupplierConversationMessage(Base):
    __tablename__ = "supplier_conversation_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    supplier_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    supplier_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    direction: Mapped[str] = mapped_column(String(20), nullable=False)
    original_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    translated_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    generated_reply: Mapped[str | None] = mapped_column(Text, nullable=True)
    risk_level: Mapped[str | None] = mapped_column(String(20), nullable=True)
    risk_notes: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    state: Mapped[str | None] = mapped_column(String(50), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    user: Mapped[User] = relationship(back_populates="supplier_conversations")


class SupplierChat(Base):
    __tablename__ = "supplier_chats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(50), default="IN_PROGRESS", nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    user: Mapped[User] = relationship(back_populates="supplier_chats")


class NegotiationTask(Base):
    __tablename__ = "negotiation_tasks"

    task_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    supplier_url: Mapped[str] = mapped_column(Text, nullable=False)
    conditions: Mapped[str] = mapped_column(Text, nullable=False)
    product_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    supplier_chat_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_message_ru: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_message_zh: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_supplier_messages_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    last_check_result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    negotiation_memory_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    pending_suggested_reply_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    autonomy_mode_override: Mapped[str | None] = mapped_column(String(20), nullable=True)
    pending_draft_revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pending_draft_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    pending_draft_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pending_approval_token_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    pending_approval_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pending_approval_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pending_approval_consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pending_send_claim_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    pending_send_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pending_send_claim_status: Mapped[str | None] = mapped_column(String(50), nullable=True)
    auto_1688_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    auto_1688_paused_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    auto_1688_paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_negotiation_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(50), default=NegotiationTaskStatus.QUEUED.value, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class NegotiationMessage(Base):
    __tablename__ = "negotiation_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("negotiation_tasks.task_id"), index=True, nullable=False)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    direction: Mapped[str] = mapped_column(String(20), nullable=False)
    message_type: Mapped[str] = mapped_column(String(50), nullable=False)
    message_zh: Mapped[str | None] = mapped_column(Text, nullable=True)
    message_ru: Mapped[str | None] = mapped_column(Text, nullable=True)
    instruction: Mapped[str | None] = mapped_column(Text, nullable=True)
    instruction_normalized: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    context_hash: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    check_context_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(50), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class Watch1688ReplyTask(Base):
    __tablename__ = "watch_1688_reply_tasks"
    __table_args__ = (
        UniqueConstraint("telegram_user_id", "task_id", name="uq_watch_1688_reply_user_task"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    task_id: Mapped[int] = mapped_column(ForeignKey("negotiation_tasks.task_id"), index=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_notified_supplier_message_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_error_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_error_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notify_empty_every: Mapped[int | None] = mapped_column(Integer, nullable=True)
    consecutive_empty_checks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    task: Mapped[NegotiationTask] = relationship()

class Watch1688PendingNotification(Base):
    """burnin-hf4: persisted quiet-hours event queue for the morning digest.

    One row per detected supplier reply that must reach the user in the
    first post-quiet-hours digest.  Deliberately no FK to negotiation_tasks:
    queued events survive independent task-table changes and are deleted
    right after the digest send succeeds (exactly-once).
    """

    __tablename__ = "watch_1688_pending_notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    task_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    notification_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    notification_text: Mapped[str] = mapped_column(Text, nullable=False)
    notification_metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
