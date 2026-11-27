"""SQLite 持久化层：所有投递状态都落库，重启后保留。"""
import os
import sqlite3

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
DB_PATH = os.environ.get("DRILL_DB", os.path.join(DATA_DIR, "drill.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    body             TEXT NOT NULL,
    max_copies       INTEGER NOT NULL,          -- 本轮最多发送的正文份数
    unverified_limit INTEGER NOT NULL,          -- 这封信的待核实地址数上限
    created_at       TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS recipients (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id      INTEGER NOT NULL REFERENCES messages(id),
    address         TEXT NOT NULL,
    -- pending(待投) / unverified(待核实) / delivered(收妥) / rejected(永久拒收)
    state           TEXT NOT NULL DEFAULT 'pending',
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_result     TEXT,
    last_attempt_at TEXT,
    UNIQUE(message_id, address)
);

CREATE TABLE IF NOT EXISTS rounds (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id       INTEGER NOT NULL REFERENCES messages(id),
    max_copies       INTEGER NOT NULL,          -- 本轮使用的份数额度（快照）
    unverified_limit INTEGER NOT NULL,          -- 本轮使用的待核实上限（快照）
    copies_sent      INTEGER NOT NULL DEFAULT 0,-- 本轮正文发送份数
    stop_reason      TEXT,                      -- 提前停投原因
    started_at       TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    finished_at      TEXT
);

CREATE TABLE IF NOT EXISTS round_results (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id     INTEGER NOT NULL REFERENCES rounds(id),
    recipient_id INTEGER NOT NULL REFERENCES recipients(id),
    address      TEXT NOT NULL,
    -- delivered / reply_lost / tempfail / permfail / error / skipped
    result       TEXT NOT NULL,
    detail       TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS receiver_rules (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    address  TEXT NOT NULL UNIQUE,   -- 具体地址，或 '*' 表示默认规则
    behavior TEXT NOT NULL           -- accept / tempfail / permfail / drop_after_data / drop_silent
);

CREATE TABLE IF NOT EXISTS received_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    address     TEXT NOT NULL,
    mail_from   TEXT,
    body        TEXT NOT NULL,
    behavior    TEXT NOT NULL,
    reply_sent  INTEGER NOT NULL,    -- 1=已回 250；0=收妥后断开未回
    received_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
"""


def get_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db():
    with get_db() as conn:
        conn.executescript(SCHEMA)
