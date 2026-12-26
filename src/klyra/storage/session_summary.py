"""Shared chat session history normalization and summary computation helpers.

Used by both the storage layer (save_chat_session, init_db backfill) and
admin_routes._normalize_session_history so precomputed summary columns on
chat_sessions stay in exact parity with full history normalization.
"""
from __future__ import annotations

import json


def to_json_native(value, default):
    """Parse JSON strings or normalize Python structures to JSON-safe values."""
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return default
    return json.loads(json.dumps(value, default=str))


def _coerce_list(raw) -> list:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
        except (ValueError, TypeError):
            return []
    return []


def _coerce_dict(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


def normalize_session_history_events(
    ui_history,
    gemini_history=None,
    *,
    created_at: str = "",
    modified_at: str = "",
) -> list[dict]:
    """Normalize UI/Gemini chat history into visible event dicts.

    Handles:
    - Standard event dicts (`user_transcript`, `klyra_text`, `tool_done`, `file_link`)
    - `klyra_transcript` normalized to `klyra_text`
    - Skipping internal markers (`turn_complete`, `tool_start`)
    - Legacy tuple/list format `["user"|"klyra", text, ...]`
    - Fallback to `gemini_history` when `ui_history` produces no visible events
    - Backfilling `"timestamp"` using `created_at` / `modified_at`
    """
    raw_history = _coerce_list(ui_history)
    default_user_ts = created_at or ""
    default_bot_ts = modified_at or created_at or ""

    visible: list[dict] = []
    for item in raw_history:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            role, text = item[0], item[1]
            ev_type = "user_transcript" if role == "user" else "klyra_text"
            ts = (
                item[2]
                if len(item) >= 3 and item[2]
                else (default_user_ts if role == "user" else default_bot_ts)
            )
            visible.append({"type": ev_type, "text": str(text), "timestamp": ts})
        elif isinstance(item, dict):
            ev_type = item.get("type", "")
            if ev_type in ("turn_complete", "tool_start"):
                continue
            ev_copy = dict(item)
            if ev_type == "klyra_transcript":
                ev_copy["type"] = "klyra_text"
                ev_type = "klyra_text"
            if not ev_copy.get("timestamp"):
                ev_copy["timestamp"] = (
                    default_user_ts if ev_type == "user_transcript" else default_bot_ts
                )
            if ev_type in ("user_transcript", "klyra_text", "tool_done", "file_link"):
                visible.append(ev_copy)

    if not visible and gemini_history is not None:
        gem = _coerce_dict(gemini_history)
        gem_hist = gem.get("history", []) if isinstance(gem, dict) else []
        for turn in gem_hist:
            if not isinstance(turn, dict):
                continue
            role = turn.get("role", "")
            parts = turn.get("parts", [])
            texts = [
                p.get("text", "")
                for p in parts
                if isinstance(p, dict) and p.get("text")
            ]
            combined = "\n".join(t for t in texts if t.strip()).strip()
            if combined:
                visible.append(
                    {
                        "type": "user_transcript" if role == "user" else "klyra_text",
                        "text": combined,
                        "timestamp": default_user_ts if role == "user" else default_bot_ts,
                    }
                )

    return visible


def compute_session_summary(ui_history, gemini_history=None) -> dict:
    """Compute pre-aggregated summary counters and 140-char preview for a session."""
    norm_hist = normalize_session_history_events(ui_history, gemini_history)
    attachment_count = 0
    file_link_count = 0
    preview = ""
    for ev in norm_hist:
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("type", "")
        if ev_type == "user_transcript":
            atts = ev.get("attachments")
            if isinstance(atts, list):
                attachment_count += len(atts)
            if not preview:
                txt = str(ev.get("text") or "").strip()
                if txt:
                    preview = txt[:140]
        elif ev_type == "file_link":
            file_link_count += 1

    return {
        "message_count": len(norm_hist),
        "attachment_count": attachment_count,
        "file_link_count": file_link_count,
        "preview": preview,
    }
