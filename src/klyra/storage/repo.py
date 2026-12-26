"""Data-access helpers for the storage layer.

All call sites (web server, auth routes, bootstrap) go through these
functions so the schema is never touched directly outside this module.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import func
from sqlalchemy.orm import joinedload

from klyra.storage.db import get_session_factory
from klyra.storage.models import (
    ChatSessionHistoryRecord,
    ChatSessionRecord,
    FileOwnershipRecord,
    UserRecord,
)
from klyra.storage.session_summary import compute_session_summary, to_json_native


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_json_native(value, default):
    return to_json_native(value, default)


# ── Users ──────────────────────────────────────────────────────────

def create_user(username: str, password_hash: str, role: str, courses: list[str], full_name: str | None = None, email: str | None = None) -> UserRecord:
    with get_session_factory() as session:
        user = UserRecord(
            id=uuid.uuid4().hex,
            username=username,
            full_name=full_name,
            email=email,
            password_hash=password_hash,
            role=role,
            courses_json=_to_json_native(courses, []),
            created_at=_now(),
        )
        session.add(user)
        return user


def get_user_by_username(username: str) -> UserRecord | None:
    if not username:
        return None
    clean = username.strip().lower()
    with get_session_factory() as session:
        return (
            session.query(UserRecord)
            .filter(func.lower(UserRecord.username) == clean)
            .first()
        )


def get_user_by_email(email: str) -> UserRecord | None:
    if not email or not email.strip():
        return None
    clean = email.strip().lower()
    with get_session_factory() as session:
        return (
            session.query(UserRecord)
            .filter(UserRecord.email.isnot(None))
            .filter(func.lower(UserRecord.email) == clean)
            .first()
        )


def get_user_by_id(user_id: str) -> UserRecord | None:
    with get_session_factory() as session:
        return session.query(UserRecord).filter(UserRecord.id == user_id).first()


def list_users() -> list[UserRecord]:
    with get_session_factory() as session:
        return session.query(UserRecord).order_by(UserRecord.created_at).all()


def count_users() -> int:
    with get_session_factory() as session:
        return session.query(UserRecord).count()


def update_user(user_id: str, **fields) -> UserRecord | None:
    """Updatable fields: username, password_hash, role, courses, full_name, email."""
    with get_session_factory() as session:
        user = session.query(UserRecord).filter(UserRecord.id == user_id).first()
        if user is None:
            return None
        if "username" in fields and fields["username"]:
            user.username = fields["username"]
        if "password_hash" in fields:
            user.password_hash = fields["password_hash"]
        if "role" in fields:
            user.role = fields["role"]
        if "courses" in fields:
            user.courses_json = _to_json_native(fields["courses"], [])
        if "full_name" in fields:
            user.full_name = fields["full_name"]
        if "email" in fields:
            user.email = fields["email"]
        user.modified_at = _now()
        session.add(user)
        return user


def delete_user(user_id: str) -> bool:
    with get_session_factory() as session:
        user = session.query(UserRecord).filter(UserRecord.id == user_id).first()
        if user is None:
            return False
        session.delete(user)
        return True


def user_courses(user: UserRecord) -> list[str]:
    val = user.courses_json
    if isinstance(val, list):
        return [str(x) for x in val]
    try:
        parsed = json.loads(val or "[]")
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    except (ValueError, TypeError):
        return []


# ── Chat sessions ──────────────────────────────────────────────────

def _apply_session_order(query, order_by: str):
    if order_by == "recent":
        return query.order_by(
            func.coalesce(
                func.nullif(ChatSessionRecord.modified_at, ""),
                ChatSessionRecord.created_at,
            ).desc()
        )
    return query.order_by(
        ChatSessionRecord.pinned.desc(),
        ChatSessionRecord.created_at.desc(),
    )


def _attach_legacy_fallback_if_missing(record: ChatSessionRecord | None) -> None:
    if record is not None and record.history is None:
        record._fallback_ui_history_json = record.legacy_ui_history_json
        record._fallback_gemini_history_json = record.legacy_gemini_history_json


def get_chat_session(session_id: str) -> ChatSessionRecord | None:
    with get_session_factory() as session:
        record = (
            session.query(ChatSessionRecord)
            .options(joinedload(ChatSessionRecord.history))
            .filter(ChatSessionRecord.session_id == session_id)
            .first()
        )
        _attach_legacy_fallback_if_missing(record)
        return record


def list_chat_sessions(
    owner_id: str | None = None,
    *,
    order_by: str = "pinned_created",
    limit: int | None = None,
) -> list[ChatSessionRecord]:
    """owner_id=None → all sessions (admin view).

    Queries only compact metadata + summary columns from `chat_sessions` without
    joining `chat_session_histories` or loading legacy JSON history blobs.
    """
    with get_session_factory() as session:
        query = session.query(ChatSessionRecord)
        if owner_id is not None:
            query = query.filter(ChatSessionRecord.owner_id == owner_id)
        query = _apply_session_order(query, order_by)
        if limit is not None:
            query = query.limit(limit)
        return query.all()


def list_chat_sessions_with_history(
    owner_id: str | None = None,
    *,
    order_by: str = "recent",
    limit: int | None = None,
) -> list[ChatSessionRecord]:
    """List sessions with their paired `chat_session_histories` rows loaded."""
    with get_session_factory() as session:
        query = session.query(ChatSessionRecord).options(
            joinedload(ChatSessionRecord.history)
        )
        if owner_id is not None:
            query = query.filter(ChatSessionRecord.owner_id == owner_id)
        query = _apply_session_order(query, order_by)
        if limit is not None:
            query = query.limit(limit)
        records = query.all()
        for record in records:
            _attach_legacy_fallback_if_missing(record)
        return records


def save_chat_session(
    session_id: str,
    owner_id: str,
    title: str,
    ui_history: list,
    gemini_history: dict,
) -> None:
    """Insert-or-update a chat session from chat activity.

    Title is adopted only while the stored title is still the default (so an
    auto-title from the first message can land, but a user rename is never
    clobbered — use rename_chat_session for explicit renames). Pinned state
    is preserved for existing records (only set_chat_session_pinned changes
    it), so periodic auto-saves can't accidentally unpin a chat.
    """
    ui_native = _to_json_native(ui_history, [])
    gemini_native = _to_json_native(gemini_history, {})
    summary = compute_session_summary(ui_native, gemini_native)
    now = _now()

    with get_session_factory() as session:
        record = (
            session.query(ChatSessionRecord)
            .filter(ChatSessionRecord.session_id == session_id)
            .first()
        )
        if record is None:
            record = ChatSessionRecord(
                session_id=session_id,
                owner_id=owner_id,
                title=title or "New Chat",
                pinned=False,
                created_at=now,
                legacy_ui_history_json=[],
                legacy_gemini_history_json={},
            )
            session.add(record)
        else:
            record.owner_id = owner_id
            if record.title == "New Chat" and title and title != "New Chat":
                record.title = title
        record.modified_at = now
        record.message_count = summary["message_count"]
        record.attachment_count = summary["attachment_count"]
        record.file_link_count = summary["file_link_count"]
        record.preview = summary["preview"]

        session.flush()

        history_record = (
            session.query(ChatSessionHistoryRecord)
            .filter(ChatSessionHistoryRecord.session_id == session_id)
            .first()
        )
        if history_record is None:
            history_record = ChatSessionHistoryRecord(
                session_id=session_id,
                ui_history_json=ui_native,
                gemini_history_json=gemini_native,
            )
            session.add(history_record)
        else:
            history_record.ui_history_json = ui_native
            history_record.gemini_history_json = gemini_native


def rename_chat_session(session_id: str, title: str) -> bool:
    with get_session_factory() as session:
        record = (
            session.query(ChatSessionRecord)
            .filter(ChatSessionRecord.session_id == session_id)
            .first()
        )
        if record is None:
            return False
        record.title = title or "New Chat"
        session.add(record)
        return True


def set_chat_session_pinned(session_id: str, pinned: bool) -> bool:
    with get_session_factory() as session:
        record = (
            session.query(ChatSessionRecord)
            .filter(ChatSessionRecord.session_id == session_id)
            .first()
        )
        if record is None:
            return False
        record.pinned = pinned
        session.add(record)
        return True


def delete_chat_session(session_id: str) -> bool:
    with get_session_factory() as session:
        record = (
            session.query(ChatSessionRecord)
            .filter(ChatSessionRecord.session_id == session_id)
            .first()
        )
        session.query(ChatSessionHistoryRecord).filter(
            ChatSessionHistoryRecord.session_id == session_id
        ).delete(synchronize_session=False)
        if record is None:
            return False
        session.delete(record)
        return True


# ── File ownership ─────────────────────────────────────────────────

def set_file_owner(rel_path: str, owner_id: str, subject: str) -> None:
    """Record (or overwrite) ownership of a generated file."""
    with get_session_factory() as session:
        record = (
            session.query(FileOwnershipRecord)
            .filter(FileOwnershipRecord.rel_path == rel_path)
            .first()
        )
        if record is None:
            record = FileOwnershipRecord(
                rel_path=rel_path, owner_id=owner_id, subject=subject, created_at=_now()
            )
        else:
            record.owner_id = owner_id
            record.subject = subject
        session.add(record)


def get_file_owner(rel_path: str) -> str | None:
    with get_session_factory() as session:
        record = (
            session.query(FileOwnershipRecord)
            .filter(FileOwnershipRecord.rel_path == rel_path)
            .first()
        )
        return record.owner_id if record else None


def any_files_owned_by_other(paths: list[str], owner_id: str) -> bool:
    """True if any of *paths* is owned by a different user, or has no
    ownership record (unclaimed/legacy content is admin-only, i.e. "not
    the requester's" until an admin reassigns it)."""
    if not paths:
        return False
    with get_session_factory() as session:
        records = (
            session.query(FileOwnershipRecord)
            .filter(FileOwnershipRecord.rel_path.in_(paths))
            .all()
        )
        by_path = {record.rel_path: record.owner_id for record in records}
    for path in paths:
        if by_path.get(path) != owner_id:
            return True
    return False


# ── Admin dashboard helpers ────────────────────────────────────────

def list_files_by_owner(owner_id: str) -> list[FileOwnershipRecord]:
    """All generated files recorded as owned by *owner_id*."""
    with get_session_factory() as session:
        return (
            session.query(FileOwnershipRecord)
            .filter(FileOwnershipRecord.owner_id == owner_id)
            .order_by(FileOwnershipRecord.created_at.desc())
            .all()
        )


def count_file_ownership() -> int:
    with get_session_factory() as session:
        return session.query(FileOwnershipRecord).count()


def clear_file_owner(rel_path: str) -> bool:
    """Remove an ownership record (revokes non-admin read access to the file).

    The file stays on disk but becomes admin-only until reassigned.
    """
    with get_session_factory() as session:
        record = (
            session.query(FileOwnershipRecord)
            .filter(FileOwnershipRecord.rel_path == rel_path)
            .first()
        )
        if record is None:
            return False
        session.delete(record)
        return True


def reassign_file_owner(rel_path: str, owner_id: str, subject: str) -> None:
    """Point an existing ownership record at a different user (admin tool)."""
    with get_session_factory() as session:
        record = (
            session.query(FileOwnershipRecord)
            .filter(FileOwnershipRecord.rel_path == rel_path)
            .first()
        )
        if record is None:
            record = FileOwnershipRecord(
                rel_path=rel_path, owner_id=owner_id, subject=subject, created_at=_now()
            )
        else:
            record.owner_id = owner_id
            record.subject = subject
        session.add(record)


def list_owners_by_subject(subject: str) -> list[FileOwnershipRecord]:
    with get_session_factory() as session:
        return (
            session.query(FileOwnershipRecord)
            .filter(FileOwnershipRecord.subject == subject)
            .all()
        )


def count_chat_sessions() -> int:
    with get_session_factory() as session:
        return int(session.query(func.count(ChatSessionRecord.session_id)).scalar() or 0)
