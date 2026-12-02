"""SQLite store for The Primer.

The browser still reads and writes the same keys it used in localStorage.
Those strings live in `kv`. Lessons, sessions and settings are also copied
into their own tables so the data can be queried.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "primer.db"

_LOCK = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    pin TEXT,
    adult INTEGER,
    max_minutes INTEGER,
    prize TEXT,
    first_launch_done INTEGER,
    exit_pin INTEGER,
    world TEXT,
    raw TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lessons (
    position INTEGER PRIMARY KEY,
    lesson_id TEXT,
    subject TEXT,
    grade INTEGER,
    title TEXT,
    teacher TEXT,
    done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    position INTEGER PRIMARY KEY,
    session_id TEXT,
    lesson_id TEXT,
    subject TEXT,
    title TEXT,
    at TEXT,
    level TEXT,
    example INTEGER NOT NULL DEFAULT 0,
    score_right INTEGER,
    score_total INTEGER,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS voice_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    question TEXT,
    heard TEXT,
    dropped INTEGER NOT NULL DEFAULT 0,
    ms INTEGER,
    size INTEGER,
    mime TEXT
);

CREATE INDEX IF NOT EXISTS lessons_subject ON lessons(subject);
CREATE INDEX IF NOT EXISTS sessions_subject ON sessions(subject);
CREATE INDEX IF NOT EXISTS sessions_at ON sessions(at);
"""


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with _LOCK:
        conn = connect()
        try:
            conn.executescript(_SCHEMA)
            conn.commit()
        finally:
            conn.close()


def _loads(value: str) -> Any:
    return json.loads(value)


def _text(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else str(value)


def _int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _flag(value: Any) -> int:
    return 1 if value else 0


def replace_settings(conn: sqlite3.Connection, value: str) -> None:
    try:
        data = _loads(value)
    except json.JSONDecodeError:
        return
    conn.execute("DELETE FROM settings")
    if not isinstance(data, dict):
        return
    world = data.get("world")
    conn.execute(
        """
        INSERT INTO settings (
            id, pin, adult, max_minutes, prize, first_launch_done, exit_pin, world, raw
        ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            _text(data.get("pin")) if "pin" in data else None,
            _flag(data.get("adult")) if "adult" in data else None,
            _int(data.get("maxMinutes")) if "maxMinutes" in data else None,
            _text(data.get("prize")) if "prize" in data else None,
            _flag(data.get("firstLaunchDone")) if "firstLaunchDone" in data else None,
            _flag(data.get("exitPin")) if "exitPin" in data else None,
            json.dumps(world, ensure_ascii=False) if isinstance(world, list) else None,
            json.dumps(data, ensure_ascii=False),
        ),
    )


def replace_lessons(conn: sqlite3.Connection, value: str) -> None:
    try:
        data = _loads(value)
    except json.JSONDecodeError:
        return
    rows: list[tuple] = []
    if isinstance(data, list):
        for index, lesson in enumerate(data):
            if not isinstance(lesson, dict):
                continue
            rows.append(
                (
                    index,
                    _text(lesson.get("id")),
                    _text(lesson.get("subject")),
                    _int(lesson.get("grade")),
                    _text(lesson.get("title")),
                    _text(lesson.get("teacher")),
                    _flag(lesson.get("done")),
                    _text(lesson.get("createdAt")),
                    json.dumps(lesson, ensure_ascii=False),
                )
            )
    conn.execute("DELETE FROM lessons")
    conn.executemany(
        """
        INSERT INTO lessons (
            position, lesson_id, subject, grade, title, teacher, done, created_at, payload
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def replace_sessions(conn: sqlite3.Connection, value: str) -> None:
    try:
        data = _loads(value)
    except json.JSONDecodeError:
        return
    rows: list[tuple] = []
    if isinstance(data, list):
        for index, session in enumerate(data):
            if not isinstance(session, dict):
                continue
            score = session.get("score") if isinstance(session.get("score"), dict) else {}
            rows.append(
                (
                    index,
                    _text(session.get("id")),
                    _text(session.get("lessonId")),
                    _text(session.get("subject")),
                    _text(session.get("title")),
                    _text(session.get("at")),
                    _text(session.get("level")),
                    _flag(session.get("example")),
                    _int(score.get("right")),
                    _int(score.get("total")),
                    json.dumps(session, ensure_ascii=False),
                )
            )
    conn.execute("DELETE FROM sessions")
    conn.executemany(
        """
        INSERT INTO sessions (
            position, session_id, lesson_id, subject, title, at, level,
            example, score_right, score_total, payload
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def project(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if key == "pr-settings":
        if value is None:
            conn.execute("DELETE FROM settings")
        else:
            replace_settings(conn, value)
    elif key == "pr-lessons":
        if value is None:
            conn.execute("DELETE FROM lessons")
        else:
            replace_lessons(conn, value)
    elif key == "pr-sessions":
        if value is None:
            conn.execute("DELETE FROM sessions")
        else:
            replace_sessions(conn, value)


def apply_store(items: dict[str, str], deleted: list[str]) -> None:
    with _LOCK:
        conn = connect()
        try:
            for key in deleted:
                conn.execute("DELETE FROM kv WHERE key = ?", (key,))
                project(conn, key, None)
            for key, value in items.items():
                conn.execute(
                    """
                    INSERT INTO kv (key, value, updated_at)
                    VALUES (?, ?, datetime('now'))
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, value),
                )
                project(conn, key, value)
            conn.commit()
        finally:
            conn.close()


def purge_keys(keys: set[str]) -> None:
    with _LOCK:
        conn = connect()
        try:
            conn.executemany("DELETE FROM kv WHERE key = ?", [(k,) for k in keys])
            conn.commit()
        finally:
            conn.close()


def log_voice(question: str, heard: str, dropped: bool, ms: int, size: int, mime: str) -> None:
    """Keep what the transcription heard, so a wrong recognition can be checked afterwards."""
    with _LOCK:
        conn = connect()
        try:
            conn.execute(
                "INSERT INTO voice_log (question, heard, dropped, ms, size, mime) VALUES (?, ?, ?, ?, ?, ?)",
                (question[:500], heard[:1000], 1 if dropped else 0, ms, size, mime),
            )
            conn.execute("DELETE FROM voice_log WHERE id <= (SELECT MAX(id) FROM voice_log) - 2000")
            conn.commit()
        finally:
            conn.close()


def read_voice_log(limit: int = 50) -> list[dict[str, Any]]:
    with _LOCK:
        conn = connect()
        try:
            rows = conn.execute(
                "SELECT at, question, heard, dropped, ms FROM voice_log ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        finally:
            conn.close()
    return [dict(r) for r in rows]


def read_store() -> dict[str, str]:
    with _LOCK:
        conn = connect()
        try:
            rows = conn.execute("SELECT key, value FROM kv ORDER BY key").fetchall()
        finally:
            conn.close()
    return {row["key"]: row["value"] for row in rows}


def read_settings() -> dict[str, Any] | None:
    with _LOCK:
        conn = connect()
        try:
            row = conn.execute("SELECT raw FROM settings WHERE id = 1").fetchone()
        finally:
            conn.close()
    if row is None:
        return None
    try:
        data = json.loads(row["raw"])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def read_documents(table: str) -> list[Any]:
    if table not in {"lessons", "sessions"}:
        raise ValueError(table)
    with _LOCK:
        conn = connect()
        try:
            rows = conn.execute(
                f"SELECT payload FROM {table} ORDER BY position"
            ).fetchall()
        finally:
            conn.close()
    out: list[Any] = []
    for row in rows:
        try:
            out.append(json.loads(row["payload"]))
        except json.JSONDecodeError:
            continue
    return out
