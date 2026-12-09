"""SQLite schema + seed data for the mock ERP."""
import sqlite3
import pathlib

SCHEMA = """
CREATE TABLE IF NOT EXISTS suppliers (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL,
    rating INTEGER NOT NULL, lead_time_days INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS parts (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, sku TEXT NOT NULL, safety_stock INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS inventory (
    part_id TEXT NOT NULL, supplier_id TEXT NOT NULL, qty INTEGER NOT NULL,
    PRIMARY KEY (part_id, supplier_id)
);
CREATE TABLE IF NOT EXISTS prices (
    part_id TEXT NOT NULL, supplier_id TEXT NOT NULL, unit_price REAL NOT NULL,
    PRIMARY KEY (part_id, supplier_id)
);
CREATE TABLE IF NOT EXISTS purchase_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    part_id TEXT NOT NULL, supplier_id TEXT NOT NULL,
    qty INTEGER NOT NULL, unit_price REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'created',
    approval_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    total REAL NOT NULL DEFAULT 0,
    max_items INTEGER NOT NULL DEFAULT 1,
    plan_hash TEXT,
    used_at TEXT,
    expires_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL, action TEXT NOT NULL, payload TEXT NOT NULL, result TEXT NOT NULL
);
"""

SEED = {
    "suppliers": [
        ("S1", "华东电子", "active", 5, 3),
        ("S2", "旧供应商", "inactive", 3, 30),
        ("S3", "备用供应商", "active", 2, 10),
    ],
    "parts": [
        ("P1", "服务器内存条", "MEM-32G", 50),
        ("P2", "电源模块", "PSU-800W", 20),
        ("P3", "网卡", "NIC-10G", 30),
        ("P4", "硬盘", "SSD-2T", 40),
        ("P5", "散热风扇", "FAN-120", 20),
    ],
    "inventory": [
        ("P1", "S1", 10), ("P2", "S2", 5), ("P3", "S1", 25), ("P3", "S3", 60), ("P4", "S1", 100), ("P5", "S1", 5),
    ],
    "prices": [
        ("P1", "S1", 899.0), ("P1", "S3", 950.0),
        ("P2", "S2", 420.0), ("P3", "S1", 310.0), ("P3", "S3", 299.0), ("P4", "S1", 640.0), ("P5", "S1", 120.0),
    ],
}


def connect(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def reset(path):
    p = pathlib.Path(path)
    if p.exists():
        p.unlink()
    conn = connect(path)
    conn.executescript(SCHEMA)
    for table, rows in SEED.items():
        placeholders = ",".join("?" * len(rows[0]))
        conn.executemany("INSERT INTO %s VALUES (%s)" % (table, placeholders), rows)
    conn.commit()
    conn.close()
