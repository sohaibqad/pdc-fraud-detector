"""Lightweight SQLite persistence for Detection & Benchmark runs (Proposal Section 10)."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional

import tempfile

_DEFAULT_DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pdc_runs.db")
DB_PATH = os.environ.get("PDC_DB_PATH", _DEFAULT_DB)


def _resolve_db_path() -> str:
    global DB_PATH
    try:
        parent = os.path.dirname(DB_PATH) or "."
        if os.access(parent, os.W_OK):
            return DB_PATH
    except OSError:
        pass
    DB_PATH = os.path.join(tempfile.gettempdir(), "pdc_runs.db")
    return DB_PATH


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(_resolve_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS detection_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                dataset_name TEXT NOT NULL,
                total_records INTEGER NOT NULL,
                workers INTEGER NOT NULL,
                flagged_count INTEGER NOT NULL,
                high_priority INTEGER NOT NULL,
                t_seq_sec REAL NOT NULL,
                t_par_sec REAL NOT NULL,
                speedup REAL NOT NULL,
                efficiency_pct REAL NOT NULL,
                exact_match INTEGER NOT NULL,
                precision_pct REAL,
                recall_pct REAL,
                summary_json TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS benchmark_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                sizes_label TEXT NOT NULL,
                workers_label TEXT NOT NULL,
                repeats INTEGER NOT NULL,
                peak_speedup REAL NOT NULL,
                all_exact_matches INTEGER NOT NULL,
                payload_json TEXT NOT NULL
            )
            """
        )
        conn.commit()


def save_detection_run(dataset_name: str, comparison: Dict[str, Any]) -> int:
    init_db()
    m = comparison["metrics"]
    par = comparison["parallel"]
    val = comparison["validation"]
    q = par.get("detection_quality") or {}

    # Save compact summary without huge flagged_orders array
    compact = {
        "metrics": m,
        "validation": val,
        "priority_counts": par["priority_counts"],
        "indicator_counts": par["indicator_counts"],
        "dataset_stats": par["dataset_stats"],
        "detection_quality": par.get("detection_quality"),
        "worker_telemetry": par["worker_telemetry"],
        "config": comparison["config"],
    }

    with _get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO detection_runs (
                created_at, dataset_name, total_records, workers, flagged_count,
                high_priority, t_seq_sec, t_par_sec, speedup, efficiency_pct,
                exact_match, precision_pct, recall_pct, summary_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                dataset_name,
                m["total_records"],
                m["workers"],
                par["flagged_count"],
                par["priority_counts"]["high"],
                m["t_seq_sec"],
                m["t_par_sec"],
                m["speedup"],
                m["efficiency_pct"],
                1 if val["exact_match"] else 0,
                q.get("precision"),
                q.get("recall"),
                json.dumps(compact),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def save_benchmark_run(benchmark: Dict[str, Any]) -> int:
    init_db()
    results = benchmark.get("results", [])
    peak_speedup = max((r["speedup"] for r in results), default=1.0)
    sizes_label = ", ".join(f"{s:,}" for s in benchmark.get("dataset_sizes", []))
    workers_label = ", ".join(str(w) for w in benchmark.get("worker_counts", []))

    with _get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO benchmark_runs (
                created_at, sizes_label, workers_label, repeats,
                peak_speedup, all_exact_matches, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                sizes_label,
                workers_label,
                benchmark.get("repeats", 1),
                peak_speedup,
                1 if benchmark.get("all_exact_matches") else 0,
                json.dumps(benchmark),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def list_history(limit: int = 20) -> Dict[str, List[Dict[str, Any]]]:
    init_db()
    with _get_conn() as conn:
        det_rows = conn.execute(
            """
            SELECT id, created_at, dataset_name, total_records, workers, flagged_count,
                   high_priority, t_seq_sec, t_par_sec, speedup, efficiency_pct,
                   exact_match, precision_pct, recall_pct
            FROM detection_runs
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        bench_rows = conn.execute(
            """
            SELECT id, created_at, sizes_label, workers_label, repeats,
                   peak_speedup, all_exact_matches
            FROM benchmark_runs
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

    return {
        "detection_runs": [dict(r) for r in det_rows],
        "benchmark_runs": [dict(r) for r in bench_rows],
    }


def get_benchmark_run(run_id: int) -> Optional[Dict[str, Any]]:
    init_db()
    with _get_conn() as conn:
        row = conn.execute("SELECT payload_json FROM benchmark_runs WHERE id = ?", (run_id,)).fetchone()
        return json.loads(row["payload_json"]) if row else None


def clear_history() -> None:
    init_db()
    with _get_conn() as conn:
        conn.execute("DELETE FROM detection_runs")
        conn.execute("DELETE FROM benchmark_runs")
        conn.commit()

