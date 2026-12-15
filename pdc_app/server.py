"""FastAPI backend for the Parallel E-commerce Fraud & Duplicate Order Detection Web App."""

from __future__ import annotations

import csv
import io
import os
import platform
import sys
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from pdc_app.config import TEAM_INFO, DetectionConfig
from pdc_app.data_loader import generate_synthetic_dataset, validate_and_prepare_csv
from pdc_app.engine import run_benchmark_suite, run_comparison, shutdown_warm_pools
from pdc_app.storage import (
    clear_history,
    get_benchmark_run,
    init_db,
    list_history,
    save_benchmark_run,
    save_detection_run,
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(BASE_DIR, "static")

app = FastAPI(
    title=TEAM_INFO["project_title"],
    description=TEAM_INFO["subtitle"],
    version="1.0.0",
)

# Mount static assets (CSS/JS)
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# In-memory active session state (single-user classroom demo server)
SESSION_STATE: Dict[str, Any] = {
    "dataset_name": None,
    "csv_text": None,
    "header": None,
    "data_lines": None,
    "validation_report": None,
    "planted_counts": None,
    "last_flagged_orders": [],
    "last_comparison": None,
    "last_benchmark": None,
}


class GenerateDatasetRequest(BaseModel):
    num_orders: int = Field(default=30000, ge=100, le=250000)
    anomaly_ratio: float = Field(default=0.06, ge=0.01, le=0.35)
    seed: int = Field(default=42, ge=0, le=999999)
    shuffle_cross_partition: bool = True


class AnalyzeRequest(BaseModel):
    workers: int = Field(default=4, ge=1, le=32)
    warm_pool: bool = True
    config: Optional[Dict[str, Any]] = None


class BenchmarkRequest(BaseModel):
    dataset_sizes: List[int] = Field(default_factory=lambda: [5000, 25000, 60000])
    worker_counts: List[int] = Field(default_factory=lambda: [2, 4, 8])
    repeats: int = Field(default=2, ge=1, le=5)
    warm_pool: bool = True
    anomaly_ratio: float = Field(default=0.06, ge=0.01, le=0.35)
    seed: int = Field(default=42, ge=0, le=999999)
    config: Optional[Dict[str, Any]] = None


def _preview_rows(header: List[str], data_lines: List[str], limit: int = 12) -> List[Dict[str, str]]:
    rows = []
    for line in data_lines[:limit]:
        parts = line.split(",")
        row = {col: (parts[i] if i < len(parts) else "") for i, col in enumerate(header)}
        rows.append(row)
    return rows


@app.on_event("startup")
def on_startup() -> None:
    init_db()


@app.on_event("shutdown")
def on_shutdown() -> None:
    shutdown_warm_pools()


@app.get("/")
def serve_index() -> FileResponse:
    index_path = os.path.join(STATIC_DIR, "index.html")
    if not os.path.exists(index_path):
        raise HTTPException(status_code=404, detail="Frontend index.html not found.")
    return FileResponse(index_path)


@app.get("/api/system-info")
def get_system_info() -> Dict[str, Any]:
    cpu_count = os.cpu_count() or 4
    recommended_workers = [w for w in (1, 2, 4, 8, 16) if w <= cpu_count]
    if cpu_count not in recommended_workers:
        recommended_workers.append(cpu_count)
    recommended_workers = sorted(set(recommended_workers))

    return {
        "team": TEAM_INFO,
        "hardware": {
            "cpu_count": cpu_count,
            "recommended_workers": recommended_workers,
            "python_version": sys.version.split()[0],
            "os": f"{platform.system()} {platform.release()}",
            "multiprocessing_start_method": "spawn" if platform.system() == "Windows" else "fork/spawn",
        },
        "default_config": DetectionConfig().to_dict(),
        "active_dataset": {
            "loaded": SESSION_STATE["data_lines"] is not None,
            "name": SESSION_STATE["dataset_name"],
            "row_count": len(SESSION_STATE["data_lines"]) if SESSION_STATE["data_lines"] else 0,
            "validation": SESSION_STATE["validation_report"],
            "planted_counts": SESSION_STATE["planted_counts"],
        },
    }


@app.post("/api/dataset/generate")
def api_generate_dataset(req: GenerateDatasetRequest) -> Dict[str, Any]:
    csv_text, planted_counts = generate_synthetic_dataset(
        num_orders=req.num_orders,
        anomaly_ratio=req.anomaly_ratio,
        seed=req.seed,
        shuffle_cross_partition=req.shuffle_cross_partition,
    )
    header, data_lines, report = validate_and_prepare_csv(csv_text)

    name = f"synthetic_{req.num_orders}_seed{req.seed}.csv"
    SESSION_STATE.update(
        {
            "dataset_name": name,
            "csv_text": csv_text,
            "header": header,
            "data_lines": data_lines,
            "validation_report": report.to_dict(),
            "planted_counts": planted_counts,
        }
    )

    return {
        "dataset_name": name,
        "row_count": len(data_lines),
        "validation": report.to_dict(),
        "planted_counts": planted_counts,
        "preview": _preview_rows(header, data_lines, limit=12),
    }


@app.post("/api/dataset/upload")
async def api_upload_dataset(file: UploadFile = File(...)) -> Dict[str, Any]:
    raw_bytes = await file.read()
    try:
        csv_text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        csv_text = raw_bytes.decode("latin-1")

    try:
        header, data_lines, report = validate_and_prepare_csv(csv_text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    name = file.filename or "uploaded_orders.csv"
    SESSION_STATE.update(
        {
            "dataset_name": name,
            "csv_text": csv_text,
            "header": header,
            "data_lines": data_lines,
            "validation_report": report.to_dict(),
            "planted_counts": None,
        }
    )

    return {
        "dataset_name": name,
        "row_count": len(data_lines),
        "validation": report.to_dict(),
        "planted_counts": None,
        "preview": _preview_rows(header, data_lines, limit=12),
    }


@app.get("/api/dataset/download")
def api_download_dataset() -> PlainTextResponse:
    if not SESSION_STATE["csv_text"]:
        raise HTTPException(status_code=404, detail="No active dataset loaded. Generate or upload one first.")
    filename = SESSION_STATE["dataset_name"] or "orders_dataset.csv"
    return PlainTextResponse(
        content=SESSION_STATE["csv_text"],
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/analyze")
def api_analyze(req: AnalyzeRequest) -> Dict[str, Any]:
    if not SESSION_STATE["data_lines"]:
        # Convenience fallback: auto-generate default 25,000 dataset if user clicks Run immediately
        csv_text, planted = generate_synthetic_dataset(num_orders=25000, anomaly_ratio=0.06, seed=42)
        header, data_lines, report = validate_and_prepare_csv(csv_text)
        SESSION_STATE.update(
            {
                "dataset_name": "synthetic_25000_seed42.csv",
                "csv_text": csv_text,
                "header": header,
                "data_lines": data_lines,
                "validation_report": report.to_dict(),
                "planted_counts": planted,
            }
        )

    cfg = DetectionConfig.from_dict(req.config)
    try:
        comparison = run_comparison(
            data_lines=SESSION_STATE["data_lines"],
            config=cfg,
            num_workers=req.workers,
            max_flagged_returned=250,
            warm_pool=req.warm_pool,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Analysis failed: {exc}")

    all_flagged = comparison.pop("_all_flagged_orders", [])
    SESSION_STATE["last_flagged_orders"] = all_flagged
    SESSION_STATE["last_comparison"] = comparison

    run_id = save_detection_run(SESSION_STATE["dataset_name"] or "dataset.csv", comparison)
    comparison["run_id"] = run_id
    comparison["dataset_name"] = SESSION_STATE["dataset_name"]
    return comparison


@app.get("/api/flagged")
def api_get_flagged(
    priority: Optional[str] = Query(default=None),
    indicator: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> Dict[str, Any]:
    orders = SESSION_STATE.get("last_flagged_orders", [])
    filtered = orders

    if priority and priority != "all":
        filtered = [o for o in filtered if o["priority"] == priority]
    if indicator and indicator != "all":
        filtered = [o for o in filtered if indicator in o["indicators"]]
    if search and search.strip():
        q = search.strip().lower()
        filtered = [
            o
            for o in filtered
            if q in o["order_id"].lower()
            or q in o["customer_id"].lower()
            or q in o["product_id"].lower()
            or q in o["device_id_hash"].lower()
            or q in o["address_hash"].lower()
        ]

    total = len(filtered)
    page = filtered[offset : offset + limit]
    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "items": page,
    }


@app.get("/api/flagged/export")
def api_export_flagged() -> StreamingResponse:
    orders = SESSION_STATE.get("last_flagged_orders", [])
    if not orders:
        raise HTTPException(status_code=404, detail="No flagged orders available. Run analysis first.")

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "order_id",
            "customer_id",
            "product_id",
            "order_timestamp",
            "amount",
            "risk_score",
            "priority",
            "indicators",
            "reasons",
            "device_id_hash",
            "ip_hash",
            "address_hash",
            "fingerprint",
            "partition_id",
            "synthetic_label",
        ]
    )
    for o in orders:
        writer.writerow(
            [
                o["order_id"],
                o["customer_id"],
                o["product_id"],
                o["order_timestamp"],
                o["amount"],
                o["risk_score"],
                o["priority"],
                "; ".join(o["indicators"]),
                " | ".join(o["reasons"]),
                o["device_id_hash"],
                o["ip_hash"],
                o["address_hash"],
                o["fingerprint"],
                o["partition_id"],
                o.get("synthetic_label") or "",
            ]
        )

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="flagged_orders_report.csv"'},
    )


@app.post("/api/benchmark")
def api_run_benchmark(req: BenchmarkRequest) -> Dict[str, Any]:
    cfg = DetectionConfig.from_dict(req.config)
    try:
        result = run_benchmark_suite(
            dataset_sizes=req.dataset_sizes,
            worker_counts=req.worker_counts,
            repeats=req.repeats,
            config=cfg,
            anomaly_ratio=req.anomaly_ratio,
            seed=req.seed,
            warm_pool=req.warm_pool,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Benchmark failed: {exc}")

    run_id = save_benchmark_run(result)
    result["run_id"] = run_id
    SESSION_STATE["last_benchmark"] = result
    return result


@app.get("/api/benchmark/export")
def api_export_benchmark() -> StreamingResponse:
    bench = SESSION_STATE.get("last_benchmark")
    if not bench or not bench.get("results"):
        raise HTTPException(status_code=404, detail="No benchmark results available. Run a benchmark first.")

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "dataset_size",
            "workers",
            "mode",
            "avg_time_sec",
            "min_time_sec",
            "max_time_sec",
            "avg_stage1_sec",
            "avg_stage2_sec",
            "speedup",
            "efficiency_pct",
            "throughput_rps",
            "flagged_count",
            "exact_match",
        ]
    )
    for r in bench["results"]:
        writer.writerow(
            [
                r["dataset_size"],
                r["workers"],
                r["mode"],
                r["avg_time_sec"],
                r["min_time_sec"],
                r["max_time_sec"],
                r["avg_stage1_sec"],
                r["avg_stage2_sec"],
                r["speedup"],
                r["efficiency_pct"],
                r["throughput_rps"],
                r["flagged_count"],
                r["exact_match"],
            ]
        )

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="pdc_benchmark_results.csv"'},
    )


@app.get("/api/history")
def api_history() -> Dict[str, Any]:
    return list_history(limit=25)


@app.get("/api/history/benchmark/{run_id}")
def api_load_benchmark_history(run_id: int) -> Dict[str, Any]:
    data = get_benchmark_run(run_id)
    if not data:
        raise HTTPException(status_code=404, detail=f"Benchmark run #{run_id} not found.")
    SESSION_STATE["last_benchmark"] = data
    return data


@app.delete("/api/history")
def api_clear_history() -> Dict[str, str]:
    clear_history()
    return {"status": "cleared"}

