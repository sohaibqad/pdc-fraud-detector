"""Core Sequential & Parallel Two-Stage E-commerce Fraud/Duplicate Detection Engine.

Architecture (Proposal Section 6, 7, 8, 11):
- Stage 1 (Map / Parallel Feature Extraction):
    Divides normalized CSV lines into P balanced partitions and runs workers in
    concurrent.futures.ProcessPoolExecutor. Each worker independently parses
    timestamps & amounts, computes privacy-safe SHA-256 fingerprints and
    64-bit integer keys, and accumulates exact integer-cent sums. Workers return
    compact C-contiguous array buffers (minimizing IPC pickling overhead).
- Stage 2 (Reduce / Global Aggregation):
    Coordinator merges compact worker buffers using vectorized NumPy grouping
    across all partitions so cross-partition duplicates, rapid order bursts,
    shared device/IP/address hashes, and dataset-wide outlier boundaries are
    detected with 100% exact equivalence to the sequential baseline.
"""

from __future__ import annotations

import math
import os
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np

from pdc_app.config import DetectionConfig
from pdc_app.data_loader import generate_synthetic_dataset, validate_and_prepare_csv
from pdc_app.worker import process_partition_worker, warmup_ping

# Optional warm worker-pool cache keyed by worker count (eliminates cold spawn overhead
# when user toggles "Warm Worker Pool" vs "Cold Spawn" to compare startup overhead!)
_WARM_POOLS: Dict[int, ProcessPoolExecutor] = {}


def _get_warm_pool(workers: int) -> ProcessPoolExecutor:
    pool = _WARM_POOLS.get(workers)
    if pool is None:
        pool = ProcessPoolExecutor(max_workers=workers)
        # Warm up workers once so OS spawn cost is amortized outside timed steady-state execution
        list(pool.map(warmup_ping, range(workers)))
        _WARM_POOLS[workers] = pool
    return pool


def shutdown_warm_pools() -> None:
    for pool in list(_WARM_POOLS.values()):
        pool.shutdown(wait=False, cancel_futures=True)
    _WARM_POOLS.clear()


def _find_shared_identifier_groups(
    id_keys: np.ndarray,
    cust_keys: np.ndarray,
    idxs: np.ndarray,
    part_ids: np.ndarray,
    min_customers: int,
) -> Tuple[Dict[int, int], int]:
    """Vectorized cross-partition shared-identifier finder.

    Returns:
        (flagged_idx_to_account_count, cross_partition_shared_count)
    """
    nonzero_mask = id_keys != 0
    if not np.any(nonzero_mask):
        return {}, 0

    nz_ids = id_keys[nonzero_mask]
    nz_custs = cust_keys[nonzero_mask]
    nz_idxs = id_keys.size  # unused placeholder
    nz_orig_idxs = idxs[nonzero_mask]
    nz_parts = part_ids[nonzero_mask]

    order = np.argsort(nz_ids, kind="mergesort")
    s_ids = nz_ids[order]
    s_custs = nz_custs[order]
    s_orig = nz_orig_idxs[order]
    s_parts = nz_parts[order]

    # Locate contiguous runs of identical identifier keys
    change = np.empty(len(s_ids) + 1, dtype=np.bool_)
    change[0] = True
    change[-1] = True
    change[1:-1] = s_ids[1:] != s_ids[:-1]
    boundaries = np.flatnonzero(change)

    starts = boundaries[:-1]
    ends = boundaries[1:]
    lengths = ends - starts

    # Only examine identifiers that appear >= min_customers times
    multi_groups = np.flatnonzero(lengths >= min_customers)

    flagged: Dict[int, int] = {}
    cross_part_groups = 0

    for g in multi_groups:
        st = int(starts[g])
        en = int(ends[g])
        distinct_custs = len(set(s_custs[st:en].tolist()))
        if distinct_custs >= min_customers:
            if len(set(s_parts[st:en].tolist())) > 1:
                cross_part_groups += 1
            for k in range(st, en):
                flagged[int(s_orig[k])] = distinct_custs

    return flagged, cross_part_groups


def _parse_raw_line_fields(line: str) -> Tuple[str, str, str, str, float, str, str, str, str]:
    parts = line.split(",")
    order_id = parts[0].strip()
    customer_id = parts[1].strip()
    product_id = parts[2].strip()
    ts_raw = parts[3].strip()
    amount = round(float(parts[4].strip()), 2)
    device_hash = parts[5].strip() if len(parts) > 5 else ""
    ip_hash = parts[6].strip() if len(parts) > 6 else ""
    address_hash = parts[7].strip() if len(parts) > 7 else ""
    synthetic_label = parts[8].strip() if len(parts) > 8 else ""
    return order_id, customer_id, product_id, ts_raw, amount, device_hash, ip_hash, address_hash, synthetic_label


def _aggregate_and_score(
    worker_results: List[Dict[str, Any]],
    data_lines: List[str],
    config: DetectionConfig,
    include_flagged_details: bool = True,
) -> Dict[str, Any]:
    """Stage 2 Coordinator: Merge compact binary buffers globally and score all orders."""
    t_agg_start = time.perf_counter()

    worker_results_sorted = sorted(worker_results, key=lambda w: w["partition_id"])

    total_count = 0
    total_sum_cents = 0
    total_sum_sq_cents = 0
    total_malformed = 0

    worker_telemetry: List[Dict[str, Any]] = []
    idx_chunks: List[np.ndarray] = []
    ts_chunks: List[np.ndarray] = []
    amt_chunks: List[np.ndarray] = []
    fp_chunks: List[np.ndarray] = []
    cust_chunks: List[np.ndarray] = []
    dev_chunks: List[np.ndarray] = []
    ip_chunks: List[np.ndarray] = []
    addr_chunks: List[np.ndarray] = []
    part_chunks: List[np.ndarray] = []

    for res in worker_results_sorted:
        cnt = res["record_count"]
        pid_part = res["partition_id"]
        total_count += cnt
        total_sum_cents += res["sum_cents"]
        total_sum_sq_cents += res["sum_sq_cents"]
        total_malformed += res["malformed_count"]

        worker_telemetry.append(
            {
                "partition_id": pid_part,
                "worker_pid": res["worker_pid"],
                "records_processed": cnt,
                "malformed_skipped": res["malformed_count"],
                "local_dup_candidates": res["local_dup_candidates"],
                "compute_time_ms": round(res["elapsed_sec"] * 1000.0, 2),
            }
        )

        if cnt > 0:
            idx_chunks.append(np.frombuffer(res["idxs"], dtype=np.uint32))
            ts_chunks.append(np.frombuffer(res["timestamps"], dtype=np.int64))
            amt_chunks.append(np.frombuffer(res["amounts_cents"], dtype=np.int64))
            fp_chunks.append(np.frombuffer(res["fp_keys"], dtype=np.uint64))
            cust_chunks.append(np.frombuffer(res["cust_keys"], dtype=np.uint64))
            dev_chunks.append(np.frombuffer(res["dev_keys"], dtype=np.uint64))
            ip_chunks.append(np.frombuffer(res["ip_keys"], dtype=np.uint64))
            addr_chunks.append(np.frombuffer(res["addr_keys"], dtype=np.uint64))
            part_chunks.append(np.full(cnt, pid_part, dtype=np.int16))

    if total_count == 0:
        raise ValueError("No valid order records could be parsed from the input dataset.")

    # Concatenate into contiguous global arrays (near-instant C memcpy)
    idxs = np.concatenate(idx_chunks) if len(idx_chunks) > 1 else idx_chunks[0]
    timestamps = np.concatenate(ts_chunks) if len(ts_chunks) > 1 else ts_chunks[0]
    amounts_cents = np.concatenate(amt_chunks) if len(amt_chunks) > 1 else amt_chunks[0]
    fp_keys = np.concatenate(fp_chunks) if len(fp_chunks) > 1 else fp_chunks[0]
    cust_keys = np.concatenate(cust_chunks) if len(cust_chunks) > 1 else cust_chunks[0]
    dev_keys = np.concatenate(dev_chunks) if len(dev_chunks) > 1 else dev_chunks[0]
    ip_keys = np.concatenate(ip_chunks) if len(ip_chunks) > 1 else ip_chunks[0]
    addr_keys = np.concatenate(addr_chunks) if len(addr_chunks) > 1 else addr_chunks[0]
    part_ids = np.concatenate(part_chunks) if len(part_chunks) > 1 else part_chunks[0]

    # Exact integer-cent global statistics (strictly associative -> bit-identical across workers)
    mean_cents = total_sum_cents / total_count
    var_cents = max(0.0, (total_sum_sq_cents / total_count) - (mean_cents * mean_cents))
    global_mean = round(mean_cents / 100.0, 4)
    global_std = round(math.sqrt(var_cents) / 100.0, 4)
    outlier_boundary = round(global_mean + config.outlier_z_score * global_std, 2)
    threshold_cents = int(round(config.amount_threshold * 100))
    outlier_boundary_cents = int(round(outlier_boundary * 100))

    cross_partition_catches = {
        "duplicate_groups": 0,
        "burst_customers": 0,
        "shared_identifiers": 0,
    }

    # --- Rule 1: Possible Duplicate (cross-partition fingerprint grouping) ---
    dup_info: Dict[int, Tuple[int, int]] = {}  # orig_idx -> (partner_idx, delta_sec)
    fp_order = np.argsort(fp_keys, kind="mergesort")
    s_fp = fp_keys[fp_order]
    s_ts = timestamps[fp_order]
    s_idx = idxs[fp_order]
    s_part = part_ids[fp_order]

    fp_change = np.empty(total_count + 1, dtype=np.bool_)
    fp_change[0] = True
    fp_change[-1] = True
    fp_change[1:-1] = s_fp[1:] != s_fp[:-1]
    fp_bounds = np.flatnonzero(fp_change)
    fp_starts = fp_bounds[:-1]
    fp_ends = fp_bounds[1:]
    dup_groups = np.flatnonzero((fp_ends - fp_starts) >= 2)

    dup_win = config.duplicate_window_seconds
    for g in dup_groups:
        st = int(fp_starts[g])
        en = int(fp_ends[g])
        group_items = sorted(
            [(int(s_ts[k]), int(s_idx[k]), int(s_part[k])) for k in range(st, en)],
            key=lambda x: (x[0], x[1]),
        )
        group_cross = False
        for i in range(1, len(group_items)):
            ts_p, idx_p, part_p = group_items[i - 1]
            ts_c, idx_c, part_c = group_items[i]
            delta = ts_c - ts_p
            if delta <= dup_win:
                if part_p != part_c:
                    group_cross = True
                if idx_p not in dup_info:
                    dup_info[idx_p] = (idx_c, delta)
                if idx_c not in dup_info:
                    dup_info[idx_c] = (idx_p, delta)
        if group_cross:
            cross_partition_catches["duplicate_groups"] += 1

    # --- Rule 2: Rapid Order Burst (cross-partition customer sliding window) ---
    burst_info: Dict[int, Tuple[int, int]] = {}  # orig_idx -> (burst_count, span_sec)
    burst_win = config.burst_window_seconds
    burst_min = config.burst_min_orders

    c_order = np.argsort(cust_keys, kind="mergesort")
    sc_key = cust_keys[c_order]
    sc_ts = timestamps[c_order]
    sc_idx = idxs[c_order]
    sc_part = part_ids[c_order]

    c_change = np.empty(total_count + 1, dtype=np.bool_)
    c_change[0] = True
    c_change[-1] = True
    c_change[1:-1] = sc_key[1:] != sc_key[:-1]
    c_bounds = np.flatnonzero(c_change)
    c_starts = c_bounds[:-1]
    c_ends = c_bounds[1:]
    burst_candidates = np.flatnonzero((c_ends - c_starts) >= burst_min)

    for g in burst_candidates:
        st = int(c_starts[g])
        en = int(c_ends[g])
        items = sorted(
            [(int(sc_ts[k]), int(sc_idx[k]), int(sc_part[k])) for k in range(st, en)],
            key=lambda x: (x[0], x[1]),
        )
        left = 0
        local_flagged: Dict[int, Tuple[int, int]] = {}
        parts_in_burst: Set[int] = set()
        for right in range(len(items)):
            while items[right][0] - items[left][0] > burst_win:
                left += 1
            cnt_win = right - left + 1
            if cnt_win >= burst_min:
                span = items[right][0] - items[left][0]
                for k in range(left, right + 1):
                    idx_k = items[k][1]
                    parts_in_burst.add(items[k][2])
                    prev = local_flagged.get(idx_k)
                    if prev is None or cnt_win > prev[0]:
                        local_flagged[idx_k] = (cnt_win, span)
        if local_flagged:
            if len(parts_in_burst) > 1:
                cross_partition_catches["burst_customers"] += 1
            burst_info.update(local_flagged)

    # --- Rule 3: Shared Identifiers (cross-partition customer-set union) ---
    shared_dev: Dict[int, int] = {}
    shared_ip: Dict[int, int] = {}
    shared_addr: Dict[int, int] = {}

    if config.check_shared_device:
        shared_dev, cross_d = _find_shared_identifier_groups(
            dev_keys, cust_keys, idxs, part_ids, config.shared_min_customers
        )
        cross_partition_catches["shared_identifiers"] += cross_d
    if config.check_shared_ip:
        shared_ip, cross_i = _find_shared_identifier_groups(
            ip_keys, cust_keys, idxs, part_ids, config.shared_min_customers
        )
        cross_partition_catches["shared_identifiers"] += cross_i
    if config.check_shared_address:
        shared_addr, cross_a = _find_shared_identifier_groups(
            addr_keys, cust_keys, idxs, part_ids, config.shared_min_customers
        )
        cross_partition_catches["shared_identifiers"] += cross_a

    # --- Rule 4: Unusual Amount (vectorized global threshold & outlier boundary check) ---
    exceeds_fixed_mask = amounts_cents > threshold_cents
    if config.use_statistical_outlier:
        exceeds_stat_mask = amounts_cents > outlier_boundary_cents
        unusual_mask = exceeds_fixed_mask | exceeds_stat_mask
    else:
        exceeds_stat_mask = np.zeros(total_count, dtype=np.bool_)
        unusual_mask = exceeds_fixed_mask

    unusual_positions = np.flatnonzero(unusual_mask)
    unusual_info: Dict[int, Tuple[bool, bool]] = {
        int(idxs[pos]): (bool(exceeds_fixed_mask[pos]), bool(exceeds_stat_mask[pos]))
        for pos in unusual_positions
    }

    # Combine all flagged original indices
    all_flagged_idxs: Set[int] = (
        set(dup_info.keys())
        | set(burst_info.keys())
        | set(shared_dev.keys())
        | set(shared_ip.keys())
        | set(shared_addr.keys())
        | set(unusual_info.keys())
    )

    # Build quick lookup from orig_idx -> (position in arrays) ONLY for flagged orders
    # Note: idxs is strictly ascending across sorted partitions so searchsorted is O(log N)!
    indicator_counts = {
        "possible_duplicate": len(dup_info),
        "rapid_burst": len(burst_info),
        "shared_identifier": len(set(shared_dev.keys()) | set(shared_ip.keys()) | set(shared_addr.keys())),
        "unusual_amount": len(unusual_info),
    }
    priority_counts = {
        "high": 0,
        "review": 0,
        "low_flagged": 0,
        "clean": total_count - len(all_flagged_idxs),
    }

    verification_map: Dict[str, Tuple[int, Tuple[str, ...]]] = {}
    flagged_orders: List[Dict[str, Any]] = []

    for orig_idx in sorted(all_flagged_idxs):
        oid, cid, pid_prod, ts_raw, amt, dev_h, ip_h, addr_h, syn_lbl = _parse_raw_line_fields(
            data_lines[orig_idx]
        )
        arr_pos = int(np.searchsorted(idxs, orig_idx))
        part_id = int(part_ids[arr_pos])
        fp_hex = f"{int(fp_keys[arr_pos]):016x}"

        score = 0
        indicators: List[str] = []
        reasons: List[str] = []

        if orig_idx in dup_info:
            partner_idx, delta = dup_info[orig_idx]
            partner_oid = data_lines[partner_idx].split(",", 1)[0].strip()
            score += config.duplicate_points
            indicators.append("possible_duplicate")
            reasons.append(
                f"[+{config.duplicate_points}] Duplicate: Matches {partner_oid} "
                f"(same customer, product & amount within {delta}s; fp {fp_hex[:8]})"
            )

        if orig_idx in burst_info:
            cnt_win, span = burst_info[orig_idx]
            score += config.burst_points
            indicators.append("rapid_burst")
            reasons.append(
                f"[+{config.burst_points}] Rapid Burst: {cnt_win} orders by {cid} "
                f"within {span}s (window <= {burst_win}s)"
            )

        shared_parts_msg: List[str] = []
        if orig_idx in shared_dev:
            shared_parts_msg.append(f"Device {dev_h} shared across {shared_dev[orig_idx]} accounts")
        if orig_idx in shared_ip:
            shared_parts_msg.append(f"IP {ip_h} shared across {shared_ip[orig_idx]} accounts")
        if orig_idx in shared_addr:
            shared_parts_msg.append(f"Address {addr_h} shared across {shared_addr[orig_idx]} accounts")
        if shared_parts_msg:
            score += config.shared_identifier_points
            indicators.append("shared_identifier")
            reasons.append(f"[+{config.shared_identifier_points}] Shared ID: {'; '.join(shared_parts_msg)}")

        if orig_idx in unusual_info:
            ex_fix, ex_stat = unusual_info[orig_idx]
            score += config.unusual_amount_points
            indicators.append("unusual_amount")
            parts_msg = []
            if ex_fix:
                parts_msg.append(f"threshold ${config.amount_threshold:,.2f}")
            if ex_stat:
                parts_msg.append(f"outlier boundary ${outlier_boundary:,.2f} (z={config.outlier_z_score})")
            reasons.append(
                f"[+{config.unusual_amount_points}] Unusual Amount: ${amt:,.2f} exceeds {' & '.join(parts_msg)}"
            )

        if score >= config.high_priority_threshold:
            priority = "high"
            priority_counts["high"] += 1
        elif score >= config.review_priority_threshold:
            priority = "review"
            priority_counts["review"] += 1
        else:
            priority = "low"
            priority_counts["low_flagged"] += 1

        verification_map[oid] = (score, tuple(indicators))

        if include_flagged_details:
            flagged_orders.append(
                {
                    "order_id": oid,
                    "customer_id": cid,
                    "product_id": pid_prod,
                    "order_timestamp": ts_raw,
                    "amount": amt,
                    "device_id_hash": dev_h,
                    "ip_hash": ip_h,
                    "address_hash": addr_h,
                    "fingerprint": fp_hex,
                    "partition_id": part_id,
                    "risk_score": score,
                    "priority": priority,
                    "indicators": indicators,
                    "reasons": reasons,
                    "synthetic_label": syn_lbl or None,
                }
            )

    if include_flagged_details:
        flagged_orders.sort(key=lambda r: (-r["risk_score"], r["order_id"]))

    # Ground-truth Detection Precision / Recall / F1 (when synthetic_label column is populated)
    detection_quality = None
    first_parts = data_lines[int(idxs[0])].split(",")
    if len(first_parts) > 8 and first_parts[8].strip():
        tp = fp_cnt = tn = fn = 0
        label_recall: Dict[str, Dict[str, int]] = defaultdict(lambda: {"total": 0, "flagged": 0})
        for orig_idx in idxs.tolist():
            line = data_lines[orig_idx]
            lbl = line.rsplit(",", 1)[-1].strip()
            if not lbl:
                continue
            is_true_anom = lbl != "normal"
            is_pred_flagged = orig_idx in all_flagged_idxs
            entry = label_recall[lbl]
            entry["total"] += 1
            if is_pred_flagged:
                entry["flagged"] += 1
            if is_true_anom and is_pred_flagged:
                tp += 1
            elif not is_true_anom and is_pred_flagged:
                fp_cnt += 1
            elif not is_true_anom and not is_pred_flagged:
                tn += 1
            else:
                fn += 1

        if (tp + fp_cnt + tn + fn) > 0:
            precision = tp / (tp + fp_cnt) if (tp + fp_cnt) > 0 else 0.0
            recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
            f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
            detection_quality = {
                "tp": tp,
                "fp": fp_cnt,
                "tn": tn,
                "fn": fn,
                "precision": round(precision * 100.0, 2),
                "recall": round(recall * 100.0, 2),
                "f1_score": round(f1 * 100.0, 2),
                "by_label": {
                    lbl: {
                        "total": d["total"],
                        "flagged": d["flagged"],
                        "rate_pct": round((d["flagged"] / d["total"] * 100.0) if d["total"] else 0.0, 2),
                    }
                    for lbl, d in sorted(label_recall.items())
                },
            }

    stage2_time_sec = time.perf_counter() - t_agg_start

    return {
        "total_records": total_count,
        "malformed_records": total_malformed,
        "flagged_count": len(verification_map),
        "priority_counts": priority_counts,
        "indicator_counts": indicator_counts,
        "dataset_stats": {
            "mean_amount": round(global_mean, 2),
            "std_amount": round(global_std, 2),
            "outlier_boundary": outlier_boundary,
            "fixed_threshold": config.amount_threshold,
        },
        "cross_partition_catches": cross_partition_catches,
        "detection_quality": detection_quality,
        "worker_telemetry": worker_telemetry,
        "stage2_time_sec": stage2_time_sec,
        "flagged_orders": flagged_orders,
        "_verification_map": verification_map,
    }


def _partition_lines(data_lines: List[str], num_partitions: int) -> List[Tuple[int, int, str]]:
    """Split normalized CSV lines into balanced contiguous chunks."""
    n = len(data_lines)
    p = max(1, min(int(num_partitions), n))
    base = n // p
    rem = n % p
    chunks: List[Tuple[int, int, str]] = []
    pos = 0
    for part_id in range(p):
        size = base + (1 if part_id < rem else 0)
        end = pos + size
        chunks.append((part_id, pos, "\n".join(data_lines[pos:end])))
        pos = end
    return chunks


def run_sequential(
    data_lines: List[str],
    config: DetectionConfig,
    include_flagged_details: bool = True,
) -> Dict[str, Any]:
    """Run the complete two-stage pipeline sequentially in a single process (Baseline)."""
    t_total_start = time.perf_counter()
    cfg_dict = config.to_dict()

    t_part_start = time.perf_counter()
    chunk_text = "\n".join(data_lines)
    partition_time_sec = time.perf_counter() - t_part_start

    t_stage1_start = time.perf_counter()
    worker_out = process_partition_worker((0, 0, chunk_text, cfg_dict))
    stage1_time_sec = time.perf_counter() - t_stage1_start

    agg = _aggregate_and_score(
        [worker_out], data_lines, config, include_flagged_details=include_flagged_details
    )
    total_time_sec = time.perf_counter() - t_total_start

    agg.update(
        {
            "mode": "sequential",
            "workers": 1,
            "total_time_sec": round(total_time_sec, 6),
            "partition_time_sec": round(partition_time_sec, 6),
            "stage1_time_sec": round(stage1_time_sec, 6),
            "stage2_time_sec": round(agg["stage2_time_sec"], 6),
            "throughput_rps": round(agg["total_records"] / total_time_sec, 1) if total_time_sec > 0 else 0.0,
        }
    )
    return agg


def run_parallel(
    data_lines: List[str],
    config: DetectionConfig,
    num_workers: int = 4,
    include_flagged_details: bool = True,
    warm_pool: bool = False,
) -> Dict[str, Any]:
    """Run Stage 1 across multiple worker processes with ProcessPoolExecutor, then Stage 2 merge."""
    max_cpus = os.cpu_count() or 4
    workers = max(1, min(int(num_workers), max_cpus * 2, len(data_lines)))
    if workers == 1:
        res = run_sequential(data_lines, config, include_flagged_details=include_flagged_details)
        res["mode"] = "parallel_1w"
        return res

    # If using warm pool, ensure pool is initialized before timing steady-state execution
    warm_executor = _get_warm_pool(workers) if warm_pool else None

    t_total_start = time.perf_counter()
    cfg_dict = config.to_dict()

    t_part_start = time.perf_counter()
    chunks = _partition_lines(data_lines, workers)
    worker_args = [(pid, start_idx, chunk_text, cfg_dict) for (pid, start_idx, chunk_text) in chunks]
    partition_time_sec = time.perf_counter() - t_part_start

    t_stage1_start = time.perf_counter()
    if warm_executor is not None:
        worker_outputs = list(warm_executor.map(process_partition_worker, worker_args))
    else:
        with ProcessPoolExecutor(max_workers=workers) as executor:
            worker_outputs = list(executor.map(process_partition_worker, worker_args))
    stage1_time_sec = time.perf_counter() - t_stage1_start

    agg = _aggregate_and_score(
        worker_outputs, data_lines, config, include_flagged_details=include_flagged_details
    )
    total_time_sec = time.perf_counter() - t_total_start

    max_worker_compute = max((w["compute_time_ms"] / 1000.0 for w in agg["worker_telemetry"]), default=0.0)
    ipc_spawn_overhead = max(0.0, stage1_time_sec - max_worker_compute)

    agg.update(
        {
            "mode": "parallel_warm" if warm_pool else "parallel_cold",
            "warm_pool": warm_pool,
            "workers": workers,
            "total_time_sec": round(total_time_sec, 6),
            "partition_time_sec": round(partition_time_sec, 6),
            "stage1_time_sec": round(stage1_time_sec, 6),
            "stage2_time_sec": round(agg["stage2_time_sec"], 6),
            "ipc_spawn_overhead_sec": round(ipc_spawn_overhead, 6),
            "throughput_rps": round(agg["total_records"] / total_time_sec, 1) if total_time_sec > 0 else 0.0,
        }
    )
    return agg


def validate_equivalence(seq_result: Dict[str, Any], par_result: Dict[str, Any]) -> Dict[str, Any]:
    """Step 4: Prove Sequential and Parallel produce identical flagged IDs, indicators, and scores."""
    seq_map: Dict[str, Tuple[int, Tuple[str, ...]]] = seq_result["_verification_map"]
    par_map: Dict[str, Tuple[int, Tuple[str, ...]]] = par_result["_verification_map"]

    seq_ids = set(seq_map.keys())
    par_ids = set(par_map.keys())

    missing_in_parallel = sorted(seq_ids - par_ids)
    extra_in_parallel = sorted(par_ids - seq_ids)

    score_mismatches = 0
    indicator_mismatches = 0
    for oid in seq_ids & par_ids:
        s_score, s_inds = seq_map[oid]
        p_score, p_inds = par_map[oid]
        if s_score != p_score:
            score_mismatches += 1
        if s_inds != p_inds:
            indicator_mismatches += 1

    exact_match = (
        len(missing_in_parallel) == 0
        and len(extra_in_parallel) == 0
        and score_mismatches == 0
        and indicator_mismatches == 0
    )

    return {
        "exact_match": exact_match,
        "sequential_flagged_count": len(seq_ids),
        "parallel_flagged_count": len(par_ids),
        "missing_in_parallel_count": len(missing_in_parallel),
        "extra_in_parallel_count": len(extra_in_parallel),
        "score_mismatches": score_mismatches,
        "indicator_mismatches": indicator_mismatches,
        "cross_partition_catches": par_result["cross_partition_catches"],
    }


def strip_internal(result: Dict[str, Any]) -> Dict[str, Any]:
    """Remove private internal verification map before JSON serialization."""
    return {k: v for k, v in result.items() if not k.startswith("_")}


def run_comparison(
    data_lines: List[str],
    config: DetectionConfig,
    num_workers: int = 4,
    max_flagged_returned: int = 500,
    warm_pool: bool = True,
) -> Dict[str, Any]:
    """Run BOTH sequential baseline and parallel version, compute speedup, and validate equivalence."""
    seq_res = run_sequential(data_lines, config, include_flagged_details=False)
    par_res = run_parallel(
        data_lines, config, num_workers=num_workers, include_flagged_details=True, warm_pool=warm_pool
    )
    validation = validate_equivalence(seq_res, par_res)

    t_seq = seq_res["total_time_sec"]
    t_par = par_res["total_time_sec"]
    workers = par_res["workers"]
    speedup = round(t_seq / t_par, 3) if t_par > 0 else 0.0
    efficiency_pct = round((speedup / workers) * 100.0, 2) if workers > 0 else 0.0

    all_flagged = par_res["flagged_orders"]
    par_clean = strip_internal(par_res)
    par_clean["flagged_orders"] = all_flagged[:max_flagged_returned]
    par_clean["flagged_total_available"] = len(all_flagged)

    seq_clean = strip_internal(seq_res)

    return {
        "config": config.to_dict(),
        "hardware_cpus": os.cpu_count() or 1,
        "metrics": {
            "total_records": par_res["total_records"],
            "workers": workers,
            "t_seq_sec": round(t_seq, 4),
            "t_par_sec": round(t_par, 4),
            "speedup": speedup,
            "efficiency_pct": efficiency_pct,
            "seq_throughput_rps": seq_res["throughput_rps"],
            "par_throughput_rps": par_res["throughput_rps"],
            "time_saved_pct": round(((t_seq - t_par) / t_seq) * 100.0, 2) if t_seq > 0 else 0.0,
        },
        "sequential": seq_clean,
        "parallel": par_clean,
        "validation": validation,
        "_all_flagged_orders": all_flagged,
    }


def run_benchmark_suite(
    dataset_sizes: List[int],
    worker_counts: List[int],
    repeats: int = 2,
    config: Optional[DetectionConfig] = None,
    anomaly_ratio: float = 0.06,
    seed: int = 42,
    warm_pool: bool = False,
) -> Dict[str, Any]:
    """Step 5: Run repeated performance experiments across dataset sizes and worker counts."""
    cfg = config or DetectionConfig()
    max_cpus = os.cpu_count() or 4
    clean_sizes = sorted({max(500, min(int(s), 250000)) for s in dataset_sizes})
    clean_workers = sorted({max(2, min(int(w), max_cpus)) for w in worker_counts if int(w) >= 2})
    repeats = max(1, min(int(repeats), 5))

    rows: List[Dict[str, Any]] = []
    all_exact_matches = True

    for size in clean_sizes:
        csv_text, _ = generate_synthetic_dataset(
            num_orders=size,
            anomaly_ratio=anomaly_ratio,
            seed=seed,
            shuffle_cross_partition=True,
        )
        _, data_lines, _ = validate_and_prepare_csv(csv_text)

        # Sequential repeats
        seq_times: List[float] = []
        seq_s1: List[float] = []
        seq_s2: List[float] = []
        first_seq = None
        for r in range(repeats):
            res = run_sequential(data_lines, cfg, include_flagged_details=False)
            if r == 0:
                first_seq = res
            seq_times.append(res["total_time_sec"])
            seq_s1.append(res["stage1_time_sec"])
            seq_s2.append(res["stage2_time_sec"])

        avg_t_seq = sum(seq_times) / len(seq_times)
        rows.append(
            {
                "dataset_size": size,
                "workers": 1,
                "mode": "Sequential (Baseline)",
                "avg_time_sec": round(avg_t_seq, 4),
                "min_time_sec": round(min(seq_times), 4),
                "max_time_sec": round(max(seq_times), 4),
                "avg_stage1_sec": round(sum(seq_s1) / len(seq_s1), 4),
                "avg_stage2_sec": round(sum(seq_s2) / len(seq_s2), 4),
                "speedup": 1.0,
                "efficiency_pct": 100.0,
                "throughput_rps": round(size / avg_t_seq, 1) if avg_t_seq > 0 else 0.0,
                "flagged_count": first_seq["flagged_count"],
                "exact_match": True,
                "detection_quality": first_seq["detection_quality"],
            }
        )

        # Parallel repeats per worker count
        for w in clean_workers:
            par_times: List[float] = []
            par_s1: List[float] = []
            par_s2: List[float] = []
            exact_ok = True
            cross_catches = {}
            for r in range(repeats):
                res = run_parallel(
                    data_lines, cfg, num_workers=w, include_flagged_details=False, warm_pool=warm_pool
                )
                if r == 0:
                    val = validate_equivalence(first_seq, res)
                    exact_ok = val["exact_match"]
                    cross_catches = val["cross_partition_catches"]
                    if not exact_ok:
                        all_exact_matches = False
                par_times.append(res["total_time_sec"])
                par_s1.append(res["stage1_time_sec"])
                par_s2.append(res["stage2_time_sec"])

            avg_t_par = sum(par_times) / len(par_times)
            speedup = avg_t_seq / avg_t_par if avg_t_par > 0 else 0.0
            eff = (speedup / w) * 100.0 if w > 0 else 0.0

            rows.append(
                {
                    "dataset_size": size,
                    "workers": w,
                    "mode": f"Parallel ({w} Workers)",
                    "avg_time_sec": round(avg_t_par, 4),
                    "min_time_sec": round(min(par_times), 4),
                    "max_time_sec": round(max(par_times), 4),
                    "avg_stage1_sec": round(sum(par_s1) / len(par_s1), 4),
                    "avg_stage2_sec": round(sum(par_s2) / len(par_s2), 4),
                    "speedup": round(speedup, 3),
                    "efficiency_pct": round(eff, 2),
                    "throughput_rps": round(size / avg_t_par, 1) if avg_t_par > 0 else 0.0,
                    "flagged_count": first_seq["flagged_count"],
                    "exact_match": exact_ok,
                    "cross_partition_catches": cross_catches,
                    "detection_quality": first_seq["detection_quality"],
                }
            )

    insights: List[str] = []
    if rows:
        par_rows = [r for r in rows if r["workers"] > 1]
        best_row = max(par_rows, key=lambda r: r["speedup"]) if par_rows else rows[0]
        insights.append(
            f"Peak parallel speedup: {best_row['speedup']:.2f}x ({best_row['efficiency_pct']:.1f}% efficiency) "
            f"at {best_row['dataset_size']:,} orders with {best_row['workers']} workers "
            f"({best_row['throughput_rps']:,.0f} records/sec)."
        )
        small_par = [r for r in rows if r["dataset_size"] == clean_sizes[0] and r["workers"] > 1]
        if small_par and any(r["speedup"] < 1.0 for r in small_par):
            insights.append(
                f"Small-dataset overhead confirmed at {clean_sizes[0]:,} orders: Windows 'spawn' process startup "
                f"and IPC overhead exceeded parallel compute gains (matching Proposal Section 11 & 14)."
            )
        largest_seq = next((r for r in rows if r["dataset_size"] == clean_sizes[-1] and r["workers"] == 1), None)
        if largest_seq and largest_seq["avg_time_sec"] > 0:
            s2_frac = largest_seq["avg_stage2_sec"] / largest_seq["avg_time_sec"]
            amdahl_max = 1.0 / max(s2_frac, 0.01)
            insights.append(
                f"Amdahl's Law serial fraction (Stage 2 Global Aggregation) at {clean_sizes[-1]:,} orders is "
                f"{s2_frac * 100:.1f}%, giving a theoretical maximum speedup ceiling of ~{amdahl_max:.1f}x."
            )

    return {
        "hardware_cpus": max_cpus,
        "dataset_sizes": clean_sizes,
        "worker_counts": [1] + clean_workers,
        "repeats": repeats,
        "warm_pool": warm_pool,
        "config": cfg.to_dict(),
        "all_exact_matches": all_exact_matches,
        "results": rows,
        "insights": insights,
    }

