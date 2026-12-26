"""Regression and integration tests for chat session column projection and SQL ordering."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm.exc import DetachedInstanceError

from klyra.auth.sessions import SESSION_COOKIE, encode_session_token
from klyra.storage import db, repo
from klyra.storage.models import ChatSessionRecord
from klyra.web import admin_routes
from klyra.web.routes import files as files_routes
from klyra.web.routes import sessions as sessions_routes


@pytest.fixture()
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point Klyra storage at a fresh SQLite DB and isolated docs dir."""
    db_path = tmp_path / "test_klyra.db"
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KLYRA_DB", str(db_path))
    monkeypatch.setenv("KLYRA_DOCS_DIR", str(docs_dir))
    monkeypatch.setattr(files_routes, "_docs_dir", lambda: docs_dir)
    db.init_db()
    sessions_routes.ACTIVE_SESSIONS.clear()
    yield db_path, docs_dir
    sessions_routes.ACTIVE_SESSIONS.clear()


def _capture_sql_statements():
    """Context manager recording all SQL statements executed on the current engine."""
    statements: list[str] = []
    engine = db._get_engine().kw["bind"]

    def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    class _Recorder:
        def __enter__(self):
            event.listen(engine, "before_cursor_execute", _before_cursor_execute)
            return statements

        def __exit__(self, exc_type, exc, tb):
            event.remove(engine, "before_cursor_execute", _before_cursor_execute)

    return _Recorder()


def _seed_session(
    session_id: str,
    owner_id: str,
    title: str,
    created_at: str,
    modified_at: str | None = None,
    pinned: bool = False,
    ui_history: list | None = None,
    gemini_history: dict | None = None,
) -> None:
    with db.get_session_factory() as session:
        session.add(
            ChatSessionRecord(
                session_id=session_id,
                owner_id=owner_id,
                title=title,
                pinned=pinned,
                created_at=created_at,
                modified_at=modified_at,
                ui_history_json=ui_history if ui_history is not None else [],
                gemini_history_json=gemini_history if gemini_history is not None else {},
            )
        )


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(sessions_routes.router)
    app.include_router(admin_routes.router)
    app.include_router(files_routes.router)
    return TestClient(app)


def test_list_chat_sessions_defers_history_by_default(isolated_db):
    user = repo.create_user("alice", "hash", "instructor", ["dbms"])
    _seed_session(
        session_id="sess-1",
        owner_id=user.id,
        title="Session One",
        created_at="2026-01-01T10:00:00+00:00",
        modified_at="2026-01-01T11:00:00+00:00",
        ui_history=[{"type": "user_transcript", "text": "hello"}],
        gemini_history={"history": [{"role": "user", "parts": [{"text": "hello"}]}]},
    )

    with _capture_sql_statements() as stmts:
        records = repo.list_chat_sessions(user.id)

    assert len(records) == 1
    rec = records[0]
    assert "ui_history_json" not in rec.__dict__
    assert "gemini_history_json" not in rec.__dict__
    assert rec.session_id == "sess-1"
    assert rec.title == "Session One"

    select_stmts = [s for s in stmts if s.lstrip().upper().startswith("SELECT")]
    assert len(select_stmts) == 1
    sql = select_stmts[0].lower()
    assert "ui_history_json" not in sql
    assert "gemini_history_json" not in sql

    # Detached deferred attributes cannot be lazily loaded after session close
    with pytest.raises(DetachedInstanceError):
        _ = rec.ui_history_json
    with pytest.raises(DetachedInstanceError):
        _ = rec.gemini_history_json


def test_list_chat_sessions_opt_in_history_flags(isolated_db):
    user = repo.create_user("bob", "hash", "instructor", ["os"])
    _seed_session(
        session_id="sess-opt",
        owner_id=user.id,
        title="Opt-In Test",
        created_at="2026-01-02T10:00:00+00:00",
        ui_history=[{"type": "user_transcript", "text": "ui-data"}],
        gemini_history={"history": [{"role": "user", "parts": [{"text": "gem-data"}]}]},
    )

    with _capture_sql_statements() as stmts_ui:
        ui_only = repo.list_chat_sessions(user.id, include_ui_history=True)
    assert "ui_history_json" in ui_only[0].__dict__
    assert "gemini_history_json" not in ui_only[0].__dict__
    assert ui_only[0].ui_history_json == [{"type": "user_transcript", "text": "ui-data"}]
    sql_ui = stmts_ui[0].lower()
    assert "ui_history_json" in sql_ui
    assert "gemini_history_json" not in sql_ui

    with _capture_sql_statements() as stmts_gem:
        gem_only = repo.list_chat_sessions(user.id, include_gemini_history=True)
    assert "ui_history_json" not in gem_only[0].__dict__
    assert "gemini_history_json" in gem_only[0].__dict__
    assert gem_only[0].gemini_history_json["history"][0]["parts"][0]["text"] == "gem-data"
    sql_gem = stmts_gem[0].lower()
    assert "ui_history_json" not in sql_gem
    assert "gemini_history_json" in sql_gem

    both = repo.list_chat_sessions(
        user.id, include_ui_history=True, include_gemini_history=True
    )
    assert "ui_history_json" in both[0].__dict__
    assert "gemini_history_json" in both[0].__dict__


def test_list_chat_sessions_sql_ordering_and_limit(isolated_db):
    user = repo.create_user("carol", "hash", "instructor", [])
    _seed_session("s-old", user.id, "Old", "2026-01-01T00:00:00+00:00", modified_at=None, pinned=False)
    _seed_session("s-new", user.id, "New", "2026-01-03T00:00:00+00:00", modified_at="2026-01-03T01:00:00+00:00", pinned=False)
    _seed_session("s-pin-old", user.id, "Pin Old", "2026-01-02T00:00:00+00:00", modified_at="2026-01-05T00:00:00+00:00", pinned=True)
    _seed_session("s-pin-new", user.id, "Pin New", "2026-01-04T00:00:00+00:00", modified_at=None, pinned=True)

    pinned_order = repo.list_chat_sessions(user.id, order_by="pinned_created_desc")
    assert [r.session_id for r in pinned_order] == [
        "s-pin-new",
        "s-pin-old",
        "s-new",
        "s-old",
    ]

    with _capture_sql_statements() as stmts:
        mod_order = repo.list_chat_sessions(user.id, order_by="modified_desc", limit=2)
    assert [r.session_id for r in mod_order] == ["s-pin-old", "s-pin-new"]
    assert "limit" in stmts[0].lower()
    assert "coalesce" in stmts[0].lower()

    assert repo.list_chat_sessions(user.id, limit=0) == []

    with pytest.raises(ValueError):
        repo.list_chat_sessions(user.id, order_by="invalid_preset")


def test_normalize_session_history_guards_deferred_attributes(isolated_db):
    user = repo.create_user("dave", "hash", "instructor", [])
    _seed_session(
        session_id="sess-def",
        owner_id=user.id,
        title="Deferred Guard",
        created_at="2026-01-01T00:00:00+00:00",
        ui_history=[{"type": "user_transcript", "text": "hi"}],
        gemini_history={"history": [{"role": "user", "parts": [{"text": "fallback"}]}]},
    )

    # Both deferred -> should not raise DetachedInstanceError
    rec_none = repo.list_chat_sessions(user.id)[0]
    assert admin_routes._normalize_session_history(rec_none) == []

    # Only ui_history loaded (empty) and gemini deferred -> fallback should not raise
    _seed_session(
        session_id="sess-empty-ui",
        owner_id=user.id,
        title="Empty UI",
        created_at="2026-01-02T00:00:00+00:00",
        ui_history=[],
        gemini_history={"history": [{"role": "user", "parts": [{"text": "from-gemini"}]}]},
    )
    recs_ui = repo.list_chat_sessions(user.id, include_ui_history=True, order_by="created_desc")
    assert admin_routes._normalize_session_history(recs_ui[0]) == []

    # Both loaded -> fallback to gemini_history_json works
    recs_both = repo.list_chat_sessions(
        user.id, include_ui_history=True, include_gemini_history=True, order_by="created_desc"
    )
    norm = admin_routes._normalize_session_history(recs_both[0])
    assert len(norm) == 1
    assert norm[0]["text"] == "from-gemini"


def test_get_sessions_route_metadata_only_and_ordering(isolated_db):
    user = repo.create_user("erin", "hash", "instructor", ["dbms"])
    _seed_session("s1", user.id, "Unpinned Old", "2026-01-01T00:00:00+00:00", pinned=False)
    _seed_session("s2", user.id, "Unpinned New", "2026-01-03T00:00:00+00:00", pinned=False)
    _seed_session("s3", user.id, "Pinned Old", "2026-01-02T00:00:00+00:00", pinned=True)
    _seed_session("s4", user.id, "Pinned New", "2026-01-04T00:00:00+00:00", pinned=True)

    client = _make_client()
    client.cookies.set(SESSION_COOKIE, encode_session_token(user.id))

    with _capture_sql_statements() as stmts:
        resp = client.get("/api/sessions")

    assert resp.status_code == 200
    payload = resp.json()
    assert [s["id"] for s in payload["sessions"]] == ["s4", "s3", "s2", "s1"]
    assert set(payload["sessions"][0].keys()) == {"id", "title", "created_at", "pinned"}

    chat_selects = [s for s in stmts if "from chat_sessions" in s.lower()]
    assert len(chat_selects) == 1
    assert "ui_history_json" not in chat_selects[0].lower()
    assert "gemini_history_json" not in chat_selects[0].lower()
    assert "order by" in chat_selects[0].lower()


def test_admin_routes_stats_sessions_and_logs(isolated_db):
    admin = repo.create_user("admin", "hash", "admin", [])
    inst = repo.create_user("inst", "hash", "instructor", ["dbms"])

    for i in range(15):
        day = f"{i + 1:02d}"
        _seed_session(
            session_id=f"sess-{i:02d}",
            owner_id=inst.id,
            title=f"Chat {i:02d}",
            created_at=f"2026-01-{day}T10:00:00+00:00",
            modified_at=f"2026-01-{day}T12:00:00+00:00" if i % 2 == 0 else None,
            ui_history=[
                {"type": "user_transcript", "text": f"Prompt {i}"},
                {"type": "klyra_text", "text": f"Reply {i}"},
            ],
            gemini_history={"history": [{"role": "user", "parts": [{"text": f"Gem {i}"}]}]},
        )

    client = _make_client()
    client.cookies.set(SESSION_COOKIE, encode_session_token(admin.id))

    # GET /api/admin/stats must use LIMIT 10 in SQL
    with _capture_sql_statements() as stmts:
        stats_resp = client.get("/api/admin/stats")
    assert stats_resp.status_code == 200
    stats = stats_resp.json()
    assert stats["chat_sessions"] == 15
    assert len(stats["recent_sessions"]) == 10
    assert stats["recent_sessions"][0]["session_id"] == "sess-14"
    assert stats["recent_sessions"][0]["message_count"] == 2
    assert stats["recent_sessions"][-1]["session_id"] == "sess-05"

    chat_selects = [
        s for s in stmts
        if "from chat_sessions" in s.lower() and "count(" not in s.lower()
    ]
    assert len(chat_selects) == 1
    assert "limit" in chat_selects[0].lower()
    assert "coalesce" in chat_selects[0].lower()

    # GET /api/admin/sessions
    all_resp = client.get("/api/admin/sessions")
    assert all_resp.status_code == 200
    all_data = all_resp.json()
    assert all_data["total"] == 15
    assert all_data["sessions"][0]["session_id"] == "sess-14"
    assert all_data["sessions"][0]["preview"] == "Prompt 14"

    # GET /api/admin/users/{user_id}/sessions
    user_resp = client.get(f"/api/admin/users/{inst.id}/sessions")
    assert user_resp.status_code == 200
    assert len(user_resp.json()["sessions"]) == 15

    # GET /api/admin/logs
    logs_resp = client.get("/api/admin/logs")
    assert logs_resp.status_code == 200
    assert len(logs_resp.json()["logs"]) > 0


def test_collect_user_artifacts_loads_ui_history_only(isolated_db):
    _, docs_dir = isolated_db
    user = repo.create_user("frank", "hash", "instructor", ["dbms"])
    gen_file = docs_dir / "dbms" / "generated" / "quiz.md"
    gen_file.parent.mkdir(parents=True, exist_ok=True)
    gen_file.write_text("# Quiz", encoding="utf-8")
    repo.set_file_owner("dbms/generated/quiz.md", user.id, "dbms")

    _seed_session(
        session_id="sess-art",
        owner_id=user.id,
        title="Artifact Chat",
        created_at="2026-01-10T10:00:00+00:00",
        ui_history=[
            {
                "type": "file_link",
                "url": "/files/dbms/generated/quiz.md",
                "name": "quiz.md",
            }
        ],
        gemini_history={"history": [{"role": "user", "parts": [{"text": "X" * 10000}]}]},
    )

    with _capture_sql_statements() as stmts:
        result = files_routes.collect_user_artifacts(user)

    assert any(a["rel_path"] == "dbms/generated/quiz.md" for a in result["artifacts"])
    chat_selects = [s for s in stmts if "from chat_sessions" in s.lower()]
    assert len(chat_selects) == 1
    assert "ui_history_json" in chat_selects[0].lower()
    assert "gemini_history_json" not in chat_selects[0].lower()

    client = _make_client()
    client.cookies.set(SESSION_COOKIE, encode_session_token(user.id))
    resp = client.get("/api/artifacts")
    assert resp.status_code == 200
    assert any(a["rel_path"] == "dbms/generated/quiz.md" for a in resp.json()["artifacts"])


def test_fifty_session_payload_under_20kb(isolated_db):
    """Benchmark regression: 50 sessions with ~19.5 KB history each load < 20 KB by default."""
    user = repo.create_user("bench", "hash", "instructor", ["dbms"])
    # ~10 KB ui_history + ~9.5 KB gemini_history per session -> ~975 KB across 50 sessions
    ui_blob = [{"type": "user_transcript", "text": "U" * 4800}, {"type": "klyra_text", "text": "K" * 4800}]
    gem_blob = {"history": [{"role": "user", "parts": [{"text": "G" * 9400}]}]}

    for i in range(50):
        _seed_session(
            session_id=f"bench-{i:03d}",
            owner_id=user.id,
            title=f"Benchmark Session {i:03d}",
            created_at=f"2026-01-01T00:{i:02d}:00+00:00",
            modified_at=f"2026-01-01T01:{i:02d}:00+00:00",
            ui_history=ui_blob,
            gemini_history=gem_blob,
        )

    def _measure_loaded_kb(**kwargs) -> float:
        recs = repo.list_chat_sessions(user.id, **kwargs)
        total_bytes = 0
        for r in recs:
            for k, v in r.__dict__.items():
                if k == "_sa_instance_state" or v is None:
                    continue
                if isinstance(v, (dict, list)):
                    total_bytes += len(json.dumps(v).encode("utf-8"))
                else:
                    total_bytes += len(str(v).encode("utf-8"))
        return total_bytes / 1024.0

    full_kb = _measure_loaded_kb(include_ui_history=True, include_gemini_history=True)
    projected_kb = _measure_loaded_kb(order_by="pinned_created_desc")

    assert full_kb > 900.0
    assert projected_kb < 20.0
