"""ORM models for users, chat sessions, and generated-file ownership."""
from __future__ import annotations

from sqlalchemy import Boolean, Column, ForeignKey, Integer, String, Text, JSON, TypeDecorator
from sqlalchemy.orm import declarative_base, deferred, relationship
from sqlalchemy.dialects.postgresql import JSONB

Base = declarative_base()


class JSONBType(TypeDecorator):
    """Platform-independent JSONB type. Uses JSONB on PostgreSQL, JSON on others."""

    impl = JSON
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(JSONB())
        return dialect.type_descriptor(JSON())


class UserRecord(Base):
    __tablename__ = "users"

    id = Column(String, primary_key=True)  # uuid4 hex
    username = Column(String, unique=True, nullable=False, index=True)
    full_name = Column(String, nullable=True)
    email = Column(String, nullable=True)
    password_hash = Column(String, nullable=False)  # pbkdf2: "salt$hash"
    # "admin" | "instructor"
    role = Column(String, nullable=False, default="instructor")
    # JSON list of subject slugs the user may work with (admin: ignored)
    courses_json = Column("courses", JSONBType, nullable=False, default=list)
    created_at = Column(String, nullable=False)
    modified_at = Column(String, nullable=True)


class ChatSessionRecord(Base):
    __tablename__ = "chat_sessions"

    session_id = Column(String, primary_key=True)
    owner_id = Column(String, nullable=False, index=True)
    title = Column(String, nullable=False, default="New Chat")
    pinned = Column(Boolean, nullable=False, default=False)
    created_at = Column(String, nullable=False)
    modified_at = Column(String, nullable=True)
    message_count = Column(Integer, nullable=False, default=0)
    attachment_count = Column(Integer, nullable=False, default=0)
    file_link_count = Column(Integer, nullable=False, default=0)
    preview = Column(Text, nullable=False, default="")
    # Legacy inline columns kept deferred during the migration phase so rolling
    # deployments or interrupted backfills never lose conversation history.
    legacy_ui_history_json = deferred(
        Column("ui_history_json", JSONBType, nullable=False, default=list)
    )
    legacy_gemini_history_json = deferred(
        Column("gemini_history_json", JSONBType, nullable=False, default=dict)
    )

    history = relationship(
        "ChatSessionHistoryRecord",
        uselist=False,
        back_populates="session",
        lazy="raise_on_sql",
        passive_deletes=True,
    )

    @property
    def ui_history_json(self):
        hist = self.__dict__.get("history")
        if hist is not None:
            return hist.ui_history_json
        return getattr(self, "_fallback_ui_history_json", [])

    @property
    def gemini_history_json(self):
        hist = self.__dict__.get("history")
        if hist is not None:
            return hist.gemini_history_json
        return getattr(self, "_fallback_gemini_history_json", {})


class ChatSessionHistoryRecord(Base):
    __tablename__ = "chat_session_histories"

    session_id = Column(
        String,
        ForeignKey("chat_sessions.session_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ui_history_json = Column(JSONBType, nullable=False, default=list)
    gemini_history_json = Column(JSONBType, nullable=False, default=dict)

    session = relationship("ChatSessionRecord", back_populates="history")


class FileOwnershipRecord(Base):
    """Who generated a file under docs/{subject}/generated/...

    Keyed by path relative to the docs/ root, e.g.
    "dbms/generated/midterm_qp.md". Source materials (uploads) are gated by
    course assignment; this table gates *generated outputs* per user.
    """

    __tablename__ = "file_ownership"

    rel_path = Column(String, primary_key=True)
    owner_id = Column(String, nullable=False, index=True)
    subject = Column(String, nullable=False, index=True)
    created_at = Column(String, nullable=False)
    modified_at = Column(String, nullable=True)