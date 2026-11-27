"""SQLite 持久化层：所有投递状态都落库，重启后保留。"""
import os
import sqlite3

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
DB_PATH = os.environ.get("DRILL_DB", os.path.join(DATA_DIR, "drill.db"))

# 实收记录按“实际收件邮箱”记账；一次 DATA 里同一邮箱无论经别名还是直投命中，
# 都只落一条 received_log，命中的封套地址另存 received_envelopes。
RECEIVED_LOG_DDL = """
CREATE TABLE IF NOT EXISTS received_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mailbox     TEXT NOT NULL,       -- 展开后的实际收件邮箱
    mail_from   TEXT,
    body        TEXT NOT NULL,
    behavior    TEXT NOT NULL,       -- 按封套地址匹配到的收信端行为
    reply_sent  INTEGER NOT NULL,    -- 1=已回 250；0=收妥后断开未回
    received_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
)
"""

RECEIVED_ENVELOPES_DDL = """
CREATE TABLE IF NOT EXISTS received_envelopes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    received_id INTEGER NOT NULL REFERENCES received_log(id) ON DELETE CASCADE,
    envelope    TEXT NOT NULL COLLATE NOCASE,  -- SMTP 封套地址（原文）
    UNIQUE(received_id, envelope)
)
"""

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

-- 别名/组：地址本身是 SMTP 封套收件地址；成员可以是实际邮箱或另一个别名/组。
CREATE TABLE IF NOT EXISTS mail_groups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    address    TEXT NOT NULL COLLATE NOCASE UNIQUE,
    kind       TEXT NOT NULL DEFAULT 'group',  -- alias(别名) / group(组)
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS group_members (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL REFERENCES mail_groups(id) ON DELETE CASCADE,
    member   TEXT NOT NULL COLLATE NOCASE,
    is_group INTEGER NOT NULL DEFAULT 0,  -- 1=引用另一个别名/组；0=实际邮箱
    position INTEGER NOT NULL DEFAULT 0,
    UNIQUE(group_id, member)
);
""" + RECEIVED_LOG_DDL + ";"

INDEXES = """
CREATE INDEX IF NOT EXISTS idx_received_log_mailbox_body
    ON received_log(mailbox, body);
CREATE INDEX IF NOT EXISTS idx_received_envelopes_envelope
    ON received_envelopes(envelope);
CREATE INDEX IF NOT EXISTS idx_group_members_group
    ON group_members(group_id, position, id);
CREATE INDEX IF NOT EXISTS idx_group_members_member
    ON group_members(member);
"""


def get_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _migrate_received_log(conn):
    """旧库的 received_log 只有 address（封套地址）；迁移为 mailbox + 封套明细。

    旧记录无法知道当时是否展开过别名，按直投处理：mailbox=原地址，
    并补一条同值封套明细，保证改组/重启后仍可按原封套地址核实。
    """
    cols = {row["name"] for row in conn.execute(
        "PRAGMA table_info(received_log)")}
    if not cols or "address" not in cols or "mailbox" in cols:
        return
    conn.executescript("""
        ALTER TABLE received_log RENAME TO received_log_old;
    """)
    conn.executescript(RECEIVED_LOG_DDL + ";" + RECEIVED_ENVELOPES_DDL + ";")
    conn.execute(
        "INSERT INTO received_log (id, mailbox, mail_from, body, behavior,"
        " reply_sent, received_at)"
        " SELECT id, address, mail_from, body, behavior, reply_sent,"
        " received_at FROM received_log_old")
    conn.execute(
        "INSERT OR IGNORE INTO received_envelopes (received_id, envelope)"
        " SELECT id, address FROM received_log_old")
    conn.execute("DROP TABLE received_log_old")


def init_db():
    with get_db() as conn:
        conn.executescript(SCHEMA)
        _migrate_received_log(conn)
        # 封套明细依赖迁移后的 received_log，放在迁移之后再建，
        # 避免旧表改名时把外键改成指向旧表
        conn.executescript(RECEIVED_ENVELOPES_DDL + ";" + INDEXES)
