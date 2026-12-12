"""SQLite 持久层：建表与连接。

数据库路径由环境变量 QUILT_DB_PATH 控制，默认放在项目根的 data/ 下，
Docker Compose 中挂载 ./data 并指向 /app/data/quilt.db。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = ROOT / "data" / "quilt.db"


def db_path() -> Path:
    raw = os.environ.get("QUILT_DB_PATH")
    return Path(raw) if raw else DEFAULT_DB_PATH


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS manifests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pieces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    manifest_id INTEGER NOT NULL REFERENCES manifests(id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    UNIQUE (manifest_id, code)
);

CREATE TABLE IF NOT EXISTS classes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    manifest_id INTEGER NOT NULL REFERENCES manifests(id) ON DELETE CASCADE,
    sort_order INTEGER NOT NULL,
    name TEXT NOT NULL,
    min_pieces INTEGER NOT NULL CHECK (min_pieces >= 1)
);

CREATE TABLE IF NOT EXISTS class_signed_pieces (
    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    piece_id INTEGER NOT NULL REFERENCES pieces(id) ON DELETE CASCADE,
    PRIMARY KEY (class_id, piece_id)
);

CREATE TABLE IF NOT EXISTS seams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    manifest_id INTEGER NOT NULL REFERENCES manifests(id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    piece_a_id INTEGER NOT NULL REFERENCES pieces(id),
    piece_b_id INTEGER NOT NULL REFERENCES pieces(id),
    length REAL NOT NULL CHECK (length > 0),
    sort_order INTEGER NOT NULL DEFAULT 0,
    UNIQUE (manifest_id, code)
);

CREATE TABLE IF NOT EXISTS cut_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    manifest_id INTEGER NOT NULL REFERENCES manifests(id) ON DELETE CASCADE,
    seam_id INTEGER NOT NULL REFERENCES seams(id) ON DELETE CASCADE,
    operator TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    cut_at TEXT NOT NULL,
    UNIQUE (manifest_id, seam_id)
);

CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    manifest_id INTEGER NOT NULL REFERENCES manifests(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    feasible INTEGER NOT NULL,
    total_cut_length REAL,
    cut_seam_ids TEXT NOT NULL DEFAULT '[]',
    assignment TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT '{}',
    -- 该版引用的实拆存档 id 序列（JSON：{"records": [...], "extra": [...]}）。
    -- NULL 表示旧格式：result_json 内嵌完整实拆明细，按原样读取。
    cut_entry_ids TEXT
);

-- 实拆存档：每次登记的不可变副本。当前台账 cut_records 可撤销/更正，
-- 存档行永不修改、永不删除；历史试算版本按存档 id 还原同一时刻的台账明细，
-- 备注等长文本全库只存一份，不再随每个版本重复落库。
CREATE TABLE IF NOT EXISTS cut_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    manifest_id INTEGER NOT NULL REFERENCES manifests(id) ON DELETE CASCADE,
    cut_id INTEGER NOT NULL,
    seam_id INTEGER NOT NULL,
    operator TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    cut_at TEXT NOT NULL,
    UNIQUE (manifest_id, cut_id)
);

CREATE INDEX IF NOT EXISTS idx_pieces_manifest ON pieces(manifest_id);
CREATE INDEX IF NOT EXISTS idx_classes_manifest ON classes(manifest_id);
CREATE INDEX IF NOT EXISTS idx_seams_manifest ON seams(manifest_id);
CREATE INDEX IF NOT EXISTS idx_cuts_manifest ON cut_records(manifest_id);
CREATE INDEX IF NOT EXISTS idx_plans_manifest ON plans(manifest_id);
CREATE INDEX IF NOT EXISTS idx_cut_entries_manifest ON cut_entries(manifest_id);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """旧库就地升级：plans 增加 cut_entry_ids 列。

    历史版本行保持原格式（result_json 内嵌完整明细、cut_entry_ids 为 NULL），
    仍按原接口原样查询；新版本行才使用存档引用。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(plans)")}
    if cols and "cut_entry_ids" not in cols:
        conn.execute("ALTER TABLE plans ADD COLUMN cut_entry_ids TEXT")


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()
