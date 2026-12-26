"""SQLAlchemy engine shared by all Klyra storage tables.

Mirrors services/job_store.py's DATABASE_URL handling so the web app
(sessions/users) and the API app (jobs) land on the same database in
production (Postgres via docker-compose) and the same local SQLite file
in development. One schema, one migration story.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import threading
import time

_engine = None
_SessionLocal = None
_engine_key: str | None = None
_engine_lock = threading.Lock()


def normalize_db_url(db_url: str) -> str:
    """Normalize PostgreSQL URLs for SQLAlchemy 2.0/2.1 compatibility.

    SQLAlchemy 2.1 changed the default ``postgresql://`` driver from ``psycopg2``
    to ``psycopg`` (v3). When only ``psycopg2`` is installed, select
    ``postgresql+psycopg2://`` explicitly.
    """
    if db_url.startswith("postgres://"):
        db_url = db_url.replace("postgres://", "postgresql://", 1)
    if db_url.startswith(("postgresql://", "postgresql+psycopg://")):
        import importlib.util

        if (
            importlib.util.find_spec("psycopg") is None
            and importlib.util.find_spec("psycopg2") is not None
        ):
            scheme, rest = db_url.split("://", 1)
            db_url = f"postgresql+psycopg2://{rest}"
    return db_url


def _current_db_key() -> str:
    db_url = os.environ.get("DATABASE_URL")
    if db_url:
        return f"url:{normalize_db_url(db_url)}"
    db_path = Path(os.environ.get("KLYRA_DB", ".db/klyra.db")).resolve()
    return f"sqlite:{db_path}"


def _get_engine():
    global _engine, _SessionLocal, _engine_key
    key = _current_db_key()
    if _engine is not None and _engine_key == key:
        return _SessionLocal
    with _engine_lock:
        key = _current_db_key()
        if _engine is None or _engine_key != key:
            if _engine is not None:
                try:
                    _engine.dispose()
                except Exception:
                    pass
            db_url = os.environ.get("DATABASE_URL")
            if db_url:
                db_url = normalize_db_url(db_url)
                _engine = create_engine(db_url, pool_size=10, max_overflow=20, pool_pre_ping=True)
            else:
                db_path = Path(os.environ.get("KLYRA_DB", ".db/klyra.db"))
                db_path.parent.mkdir(parents=True, exist_ok=True)
                _engine = create_engine(
                    f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
                )
            # expire_on_commit=False so repo helpers can return ORM objects
            # (e.g. UserRecord.id) after the session context closes.
            _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
            _engine_key = key
        return _SessionLocal


def init_db() -> None:
    """Create all tables (idempotent). Safe to call from any entry point."""
    from klyra.storage.models import Base  # local import avoids cycles

    Session = _get_engine()
    bind = Session.kw["bind"]

    # Wait briefly if PostgreSQL container is still starting up
    for attempt in range(15):
        try:
            Base.metadata.create_all(bind=bind)
            break
        except Exception:
            if attempt == 14:
                raise
            time.sleep(1.0)

    # Run idempotent schema migrations for pre-existing tables
    db_url = os.environ.get("DATABASE_URL", "")
    is_postgres = db_url.startswith("postgres")

    from sqlalchemy import text

    with Session() as session:
        # Full Name and Email
        for col in ["full_name", "email"]:
            try:
                session.execute(text(f"ALTER TABLE users ADD COLUMN {col} VARCHAR;"))
                session.commit()
            except Exception:
                session.rollback()

        # Modified At
        for table in ["users", "chat_sessions", "file_ownership"]:
            try:
                session.execute(text(f"ALTER TABLE {table} ADD COLUMN modified_at VARCHAR;"))
                session.commit()
            except Exception:
                session.rollback()

        # JSONB Migrations (Postgres only)
        if is_postgres:
            try:
                session.execute(text("ALTER TABLE users ALTER COLUMN courses TYPE JSONB USING courses::JSONB;"))
                session.commit()
            except Exception:
                session.rollback()
            try:
                session.execute(text("ALTER TABLE chat_sessions ALTER COLUMN ui_history_json TYPE JSONB USING ui_history_json::JSONB;"))
                session.commit()
            except Exception:
                session.rollback()
            try:
                session.execute(text("ALTER TABLE chat_sessions ALTER COLUMN gemini_history_json TYPE JSONB USING gemini_history_json::JSONB;"))
                session.commit()
            except Exception:
                session.rollback()


@contextmanager
def get_session_factory():
    """Yield a SQLAlchemy session with commit/rollback semantics."""
    Session = _get_engine()
    session = Session()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()