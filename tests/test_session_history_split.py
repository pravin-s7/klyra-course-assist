"""Regression tests for splitting chat_sessions metadata and chat_session_histories blobs."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from klyra.auth.dependencies import get_current_user
from klyra.storage import db, repo
from klyra.storage.models import ChatSessionHistoryRecord, ChatSessionRecord
from klyra.storage.session_summary import compute_session_summary
from klyra.web.admin_routes import _normalize_session_history
from klyra.web.admin_routes import router as admin_router
from klyra.web.routes.files import collect_user_artifacts
from klyra.web.routes.sessions import ACTIVE_SESSIONS, _load_session_from_db
from klyra.web.routes.sessions import router as sessions_router


@pytest.fixture()
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point Klyra storage at a fresh SQLite database per test."""
    db_path = tmp_path / "klyra_test.db"
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KLYRA_DB", str(db_path))
    monkeypatch.setenv("KLYRA_DOCS_DIR", str(tmp_path / "docs"))
    ACTIVE_SESSIONS.clear()
    db.init_db()
    yield db_path
    ACTIVE_SESSIONS.clear()
    if db._engine is not None:
        db._engine.dispose()
        db._engine = None
        db._SessionLocal = None
        db._engine_key = None


def _capture_sql_queries():
    """Return a context-like listener pair recording all executed SQL statements."""
    Session = db._get_engine()
    engine = Session.kw["bind"]
    queries: list[str] = []

    def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        queries.append(statement)

    event.listen(engine, "before_cursor_execute", _before_cursor_execute)

    def _stop():
        event.remove(engine, "before_cursor_execute", _before_cursor_execute)

    return queries, _stop


def _make_test_client(current_user) -> TestClient:
    app = FastAPI()
    app.include_router(sessions_router)
    app.include_router(admin_router)
    app.dependency_overrides[get_current_user] = lambda: current_user
    return TestClient(app)


def test_legacy_sqlite_migration_and_idempotency(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Pre-existing SQLite DB without chat_session_histories or summary columns migrates cleanly and idempotently."""
    db_path = tmp_path / "legacy.db"
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KLYRA_DB", str(db_path))
    if db._engine is not None:
        db._engine.dispose()
        db._engine = None
        db._SessionLocal = None
        db._engine_key = None

    # Create pre-migration schema matching the old chat_sessions table
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE users (
            id VARCHAR PRIMARY KEY,
            username VARCHAR NOT NULL UNIQUE,
            password_hash VARCHAR NOT NULL,
            role VARCHAR NOT NULL,
            courses JSON NOT NULL,
            created_at VARCHAR NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE chat_sessions (
            session_id VARCHAR PRIMARY KEY,
            owner_id VARCHAR NOT NULL,
            title VARCHAR NOT NULL,
            pinned BOOLEAN NOT NULL DEFAULT 0,
            created_at VARCHAR NOT NULL,
            ui_history_json JSON NOT NULL,
            gemini_history_json JSON NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE file_ownership (
            rel_path VARCHAR PRIMARY KEY,
            owner_id VARCHAR NOT NULL,
            subject VARCHAR NOT NULL,
            created_at VARCHAR NOT NULL
        )
        """
    )

    legacy_ui = [
        {
            "type": "user_transcript",
            "text": "Explain BCNF normalization with a concrete DBMS example.",
            "attachments": [{"name": "slides.pdf", "rel_path": "dbms/week_4/slides.pdf"}],
        },
        {"type": "tool_start", "name": "rag_search"},
        {"type": "tool_done", "name": "rag_search", "summary": "Found 3 chunks"},
        {"type": "klyra_transcript", "text": "BCNF requires every determinant to be a superkey."},
        {"type": "file_link", "name": "notes.md", "url": "/files/dbms/generated/notes.md"},
        {"type": "turn_complete"},
    ]
    legacy_gem = {
        "history": [
            {"role": "user", "parts": [{"text": "Explain BCNF"}]},
            {"role": "model", "parts": [{"text": "BCNF explanation"}]},
        ]
    }
    gemini_only_gem = {
        "history": [
            {"role": "user", "parts": [{"text": "Gemini fallback prompt"}]},
            {"role": "model", "parts": [{"text": "Gemini fallback answer"}]},
        ]
    }

    conn.execute(
        "INSERT INTO chat_sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "sess-legacy-1",
            "user-1",
            "BCNF Chat",
            1,
            "2026-01-01T10:00:00+00:00",
            json.dumps(legacy_ui),
            json.dumps(legacy_gem),
        ),
    )
    conn.execute(
        "INSERT INTO chat_sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "sess-legacy-2",
            "user-1",
            "Gemini Fallback Chat",
            0,
            "2026-01-02T10:00:00+00:00",
            json.dumps([{"type": "turn_complete"}]),
            json.dumps(gemini_only_gem),
        ),
    )
    conn.commit()
    conn.close()

    # Run startup migration twice to verify idempotency
    db.init_db()
    db.init_db()

    # Verify backfilled history rows and summary columns
    with db.get_session_factory() as session:
        hist_count = session.query(ChatSessionHistoryRecord).count()
        assert hist_count == 2
        # Legacy columns must remain readable on chat_sessions
        legacy_row = session.execute(
            text("SELECT ui_history_json, gemini_history_json FROM chat_sessions WHERE session_id = 'sess-legacy-1'")
        ).fetchone()
        assert legacy_row is not None
        assert "BCNF normalization" in str(legacy_row[0])

    s1 = repo.get_chat_session("sess-legacy-1")
    assert s1 is not None
    assert s1.message_count == 4  # user_transcript, tool_done, klyra_transcript->klyra_text, file_link
    assert s1.attachment_count == 1
    assert s1.file_link_count == 1
    assert s1.preview == "Explain BCNF normalization with a concrete DBMS example."
    assert s1.ui_history_json == legacy_ui
    assert s1.gemini_history_json == legacy_gem

    s2 = repo.get_chat_session("sess-legacy-2")
    assert s2 is not None
    assert s2.message_count == 2
    assert s2.attachment_count == 0
    assert s2.file_link_count == 0
    assert s2.preview == "Gemini fallback prompt"
    assert s2.gemini_history_json == gemini_only_gem

    # New inserts against migrated legacy SQLite table (with NOT NULL legacy columns) must succeed
    repo.save_chat_session(
        session_id="sess-new-after-migration",
        owner_id="user-1",
        title="Post Migration",
        ui_history=[{"type": "user_transcript", "text": "Hello post-migration"}],
        gemini_history={"history": []},
    )
    s3 = repo.get_chat_session("sess-new-after-migration")
    assert s3 is not None
    assert s3.message_count == 1
    assert s3.preview == "Hello post-migration"

    if db._engine is not None:
        db._engine.dispose()
        db._engine = None
        db._SessionLocal = None
        db._engine_key = None


def test_postgresql_ddl_uses_jsonb_and_foreign_key():
    """PostgreSQL dialect DDL for chat_session_histories uses JSONB and FK to chat_sessions."""
    ddl = str(
        CreateTable(ChatSessionHistoryRecord.__table__).compile(
            dialect=postgresql.dialect()
        )
    )
    assert "chat_session_histories" in ddl
    assert "ui_history_json JSONB NOT NULL" in ddl
    assert "gemini_history_json JSONB NOT NULL" in ddl
    assert "FOREIGN KEY(session_id) REFERENCES chat_sessions (session_id)" in ddl


def test_summary_parity_with_normalize_session_history(isolated_db):
    """Precomputed summary columns match _normalize_session_history across all event formats."""
    long_prompt = "A" * 200
    cases = [
        (
            "case-standard",
            [
                {"type": "user_transcript", "text": long_prompt, "attachments": [{"name": "a.pdf"}, {"name": "b.png"}]},
                {"type": "tool_start", "name": "gen"},
                {"type": "tool_done", "name": "gen", "summary": "done"},
                {"type": "klyra_transcript", "text": "Answer"},
                {"type": "file_link", "name": "qp.md", "url": "/files/ct/generated/qp.md"},
                {"type": "turn_complete"},
            ],
            {"history": []},
        ),
        (
            "case-legacy-tuples",
            [
                ["user", "Legacy tuple question"],
                ["klyra", "Legacy tuple answer"],
            ],
            {},
        ),
        (
            "case-gemini-fallback",
            [{"type": "turn_complete"}],
            {
                "history": [
                    {"role": "user", "parts": [{"text": "Fallback question"}]},
                    {"role": "model", "parts": [{"text": "Fallback response"}]},
                ]
            },
        ),
    ]

    for sid, ui_hist, gem_hist in cases:
        repo.save_chat_session(sid, "u1", f"Title {sid}", ui_hist, gem_hist)
        full_rec = repo.get_chat_session(sid)
        assert full_rec is not None

        norm_hist = _normalize_session_history(full_rec)
        expected_attachments = sum(
            len(ev["attachments"])
            for ev in norm_hist
            if ev.get("type") == "user_transcript" and isinstance(ev.get("attachments"), list)
        )
        expected_file_links = sum(1 for ev in norm_hist if ev.get("type") == "file_link")
        expected_preview = next(
            (
                str(ev.get("text") or "").strip()[:140]
                for ev in norm_hist
                if ev.get("type") == "user_transcript" and str(ev.get("text") or "").strip()
            ),
            "",
        )

        assert full_rec.message_count == len(norm_hist)
        assert full_rec.attachment_count == expected_attachments
        assert full_rec.file_link_count == expected_file_links
        assert full_rec.preview == expected_preview
        assert compute_session_summary(ui_hist, gem_hist) == {
            "message_count": len(norm_hist),
            "attachment_count": expected_attachments,
            "file_link_count": expected_file_links,
            "preview": expected_preview,
        }


def test_listing_endpoints_do_not_query_chat_session_histories(isolated_db):
    """GET /api/sessions, /api/admin/stats, /api/admin/sessions, and /api/admin/users/{id}/sessions never query chat_session_histories."""
    admin = repo.create_user("admin", "hash", "admin", [])
    inst = repo.create_user("inst1", "hash", "instructor", ["dbms"], full_name="Instructor One")

    for i in range(12):
        sid = f"sess-{i:02d}"
        owner_id = inst.id if i % 2 == 0 else admin.id
        repo.save_chat_session(
            session_id=sid,
            owner_id=owner_id,
            title=f"Chat {i:02d}",
            ui_history=[
                {
                    "type": "user_transcript",
                    "text": f"Prompt {i:02d}",
                    "attachments": [{"name": "a.pdf"}] if i % 3 == 0 else [],
                },
                {"type": "klyra_text", "text": f"Response {i:02d} " + ("x" * 2000)},
                *(
                    [{"type": "file_link", "name": "f.md", "url": "/files/dbms/generated/f.md"}]
                    if i % 4 == 0
                    else []
                ),
            ],
            gemini_history={"history": [{"role": "user", "parts": [{"text": "y" * 2000}]}]},
        )
    repo.set_chat_session_pinned("sess-00", True)

    inst_client = _make_test_client(inst)
    admin_client = _make_test_client(admin)

    # 1. GET /api/sessions
    queries, stop = _capture_sql_queries()
    try:
        res = inst_client.get("/api/sessions")
    finally:
        stop()
    assert res.status_code == 200
    data = res.json()["sessions"]
    assert len(data) == 6
    assert data[0]["id"] == "sess-00"  # pinned first
    assert data[0]["pinned"] is True
    assert list(data[0].keys()) == ["id", "title", "created_at", "pinned"]
    assert all("chat_session_histories" not in q.lower() for q in queries)
    assert all("ui_history_json" not in q.lower() and "gemini_history_json" not in q.lower() for q in queries)

    # 2. GET /api/admin/stats
    queries, stop = _capture_sql_queries()
    try:
        res = admin_client.get("/api/admin/stats")
    finally:
        stop()
    assert res.status_code == 200
    stats = res.json()
    assert stats["chat_sessions"] == 12
    assert len(stats["recent_sessions"]) == 10
    assert stats["recent_sessions"][0]["session_id"] == "sess-11"
    assert stats["recent_sessions"][0]["message_count"] == 2
    assert all("chat_session_histories" not in q.lower() for q in queries)
    assert all("ui_history_json" not in q.lower() and "gemini_history_json" not in q.lower() for q in queries)

    # 3. GET /api/admin/sessions
    queries, stop = _capture_sql_queries()
    try:
        res = admin_client.get("/api/admin/sessions")
    finally:
        stop()
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 12
    assert body["with_attachments_count"] == 4  # i=0,3,6,9
    assert body["with_files_count"] == 3  # i=0,4,8
    assert body["sessions"][0]["session_id"] == "sess-11"
    assert body["sessions"][0]["preview"] == "Prompt 11"
    assert all("chat_session_histories" not in q.lower() for q in queries)
    assert all("ui_history_json" not in q.lower() and "gemini_history_json" not in q.lower() for q in queries)

    # 4. GET /api/admin/users/{user_id}/sessions
    queries, stop = _capture_sql_queries()
    try:
        res = admin_client.get(f"/api/admin/users/{inst.id}/sessions")
    finally:
        stop()
    assert res.status_code == 200
    user_sessions = res.json()["sessions"]
    assert len(user_sessions) == 6
    assert user_sessions[0]["session_id"] == "sess-10"
    assert all("chat_session_histories" not in q.lower() for q in queries)
    assert all("ui_history_json" not in q.lower() and "gemini_history_json" not in q.lower() for q in queries)


def test_single_session_history_logs_artifacts_and_delete(
    isolated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Single-session loads, admin logs, artifact collection, and deletion work end-to-end."""
    from klyra.web.routes import files as files_routes

    admin = repo.create_user("admin", "hash", "admin", [])
    docs_dir = tmp_path / "docs"
    monkeypatch.setattr(files_routes, "_docs_dir", lambda: docs_dir)
    gen_file = docs_dir / "dbms" / "generated" / "midterm.md"
    gen_file.parent.mkdir(parents=True, exist_ok=True)
    gen_file.write_text("# Midterm", encoding="utf-8")

    ui_hist = [
        {"type": "user_transcript", "text": "Create midterm"},
        {"type": "klyra_text", "text": "Here is your midterm."},
        {"type": "file_link", "name": "midterm.md", "url": "/files/dbms/generated/midterm.md"},
    ]
    gem_hist = {"history": [{"role": "user", "parts": [{"text": "Create midterm"}]}]}
    repo.save_chat_session("sess-full", admin.id, "Midterm Chat", ui_hist, gem_hist)

    # 1. repo.get_chat_session & _load_session_from_db
    loaded = _load_session_from_db("sess-full")
    assert loaded is not None
    assert loaded["ui_history"] == ui_hist
    assert loaded["gemini_history"] == gem_hist

    # 2. GET /api/admin/sessions/{sid}/history
    admin_client = _make_test_client(admin)
    res = admin_client.get("/api/admin/sessions/sess-full/history")
    assert res.status_code == 200
    assert len(res.json()["history"]) == 3

    # 3. GET /api/admin/logs uses history helper
    logs_res = admin_client.get("/api/admin/logs")
    assert logs_res.status_code == 200
    messages = [e["message"] for e in logs_res.json()["entries"]]
    assert any("Create midterm" in m for m in messages)

    # 4. collect_user_artifacts uses history helper
    artifacts_resp = collect_user_artifacts(admin, strict_owner_only=False)
    assert any(a["rel_path"] == "dbms/generated/midterm.md" for a in artifacts_resp["artifacts"])

    # 5. Rolling-deploy fallback: row without chat_session_histories still reads legacy columns
    with db.get_session_factory() as session:
        session.execute(
            text(
                """
                INSERT INTO chat_sessions (
                    session_id, owner_id, title, pinned, created_at,
                    message_count, attachment_count, file_link_count, preview,
                    ui_history_json, gemini_history_json
                ) VALUES (
                    'sess-unmigrated', :owner_id, 'Unmigrated', 0, '2026-01-01T00:00:00+00:00',
                    1, 0, 0, 'Legacy prompt',
                    :ui_json, :gem_json
                )
                """
            ),
            {
                "owner_id": admin.id,
                "ui_json": json.dumps([{"type": "user_transcript", "text": "Legacy prompt"}]),
                "gem_json": json.dumps({"history": [{"role": "user", "parts": [{"text": "Legacy prompt"}]}]}),
            },
        )
    fallback_rec = repo.get_chat_session("sess-unmigrated")
    assert fallback_rec is not None
    assert fallback_rec.ui_history_json == [{"type": "user_transcript", "text": "Legacy prompt"}]
    assert fallback_rec.gemini_history_json["history"][0]["parts"][0]["text"] == "Legacy prompt"

    # 6. delete_chat_session removes both rows even with SQLite foreign_keys = OFF
    with db.get_session_factory() as session:
        session.execute(text("PRAGMA foreign_keys = OFF"))
    assert repo.delete_chat_session("sess-full") is True
    assert repo.delete_chat_session("sess-full") is False

    with db.get_session_factory() as session:
        assert session.query(ChatSessionRecord).filter_by(session_id="sess-full").first() is None
        assert session.query(ChatSessionHistoryRecord).filter_by(session_id="sess-full").first() is None


def test_50_session_list_payload_under_20_kb(isolated_db):
    """50 sessions with ~20 KB history each load under 20 KB via repo.list_chat_sessions."""
    user = repo.create_user("bench_user", "hash", "instructor", ["ct"])

    # ~20 KB per session across ui_history + gemini_history (~1 MB total for 50 sessions)
    ui_blob = [
        {"type": "user_transcript", "text": f"Question {j}: " + ("q" * 180)}
        for j in range(25)
    ] + [
        {"type": "klyra_text", "text": f"Answer {j}: " + ("a" * 200)}
        for j in range(25)
    ]
    gem_blob = {
        "history": [
            {"role": "user", "parts": [{"text": "g" * 400}]}
            for _ in range(25)
        ]
    }

    for i in range(50):
        repo.save_chat_session(
            session_id=f"bench-{i:03d}",
            owner_id=user.id,
            title=f"Benchmark Session {i:03d}",
            ui_history=ui_blob,
            gemini_history=gem_blob,
        )

    sessions = repo.list_chat_sessions(owner_id=user.id)
    assert len(sessions) == 50

    # Measure total raw column bytes loaded for the 50 ChatSessionRecord rows
    raw_bytes = sum(
        len(str(r.session_id).encode("utf-8"))
        + len(str(r.owner_id).encode("utf-8"))
        + len(str(r.title).encode("utf-8"))
        + 1  # pinned
        + len(str(r.created_at).encode("utf-8"))
        + len(str(r.modified_at or "").encode("utf-8"))
        + len(str(r.preview or "").encode("utf-8"))
        + len(json.dumps(r.ui_history_json).encode("utf-8"))
        + len(json.dumps(r.gemini_history_json).encode("utf-8"))
        for r in sessions
    )
    payload_kb = raw_bytes / 1024.0
    assert payload_kb < 20.0, f"Expected < 20 KB, got {payload_kb:.2f} KB"

    # Also verify /api/sessions HTTP response payload is tiny (< 10 KB)
    client = _make_test_client(user)
    resp = client.get("/api/sessions")
    assert resp.status_code == 200
    assert len(resp.content) / 1024.0 < 10.0

    # Also verify full history is intact in chat_session_histories (~1 MB total)
    full_sessions = repo.list_chat_sessions_with_history(owner_id=user.id)
    full_payload_kb = (
        len(
            json.dumps(
                [
                    {
                        "ui_history_json": r.ui_history_json,
                        "gemini_history_json": r.gemini_history_json,
                    }
                    for r in full_sessions
                ]
            ).encode("utf-8")
        )
        / 1024.0
    )
    assert full_payload_kb > 900.0
