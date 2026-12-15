"""Lightweight, stdlib-only Stage 1 Worker module for Windows ProcessPoolExecutor.

Keeping the worker in a dedicated module with zero heavy third-party imports
(e.g., no NumPy/FastAPI import inside child processes) dramatically cuts
Windows 'spawn' process startup overhead while remaining 100% pure Python stdlib.
"""

from __future__ import annotations

import array
import hashlib
import math
import os
import struct
import time
from datetime import datetime
from typing import Any, Dict, Optional, Set, Tuple


def warmup_ping(_: int) -> int:
    """Tiny no-op helper used to pre-spawn warm worker processes."""
    return os.getpid()


def _parse_timestamp_epoch(ts_str: str) -> Optional[int]:
    """Parse ISO-8601 or common timestamp strings into integer epoch seconds."""
    s = ts_str.strip()
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%m/%d/%Y %H:%M:%S", "%Y-%m-%d"):
            try:
                return int(datetime.strptime(s, fmt).timestamp())
            except ValueError:
                continue
        return None


def _hash64(payload: bytes, iterations: int = 1) -> int:
    """Compute a non-zero 64-bit unsigned integer digest from SHA-256."""
    digest = hashlib.sha256(payload).digest()
    if iterations > 1:
        for _ in range(iterations - 1):
            digest = hashlib.sha256(digest).digest()
    val = struct.unpack("<Q", digest[:8])[0]
    return val if val != 0 else 1


def process_partition_worker(args: Tuple[int, int, str, Dict[str, Any]]) -> Dict[str, Any]:
    """Stage 1 Worker: Parse partition, compute SHA-256 features, and return compact binary buffers."""
    partition_id, start_idx, chunk_text, cfg_dict = args
    t_start = time.perf_counter()
    worker_pid = os.getpid()

    check_device = bool(cfg_dict.get("check_shared_device", True))
    check_ip = bool(cfg_dict.get("check_shared_ip", True))
    check_address = bool(cfg_dict.get("check_shared_address", True))
    hash_iters = max(1, int(cfg_dict.get("hash_iterations", 1)))

    idxs = array.array("I")
    timestamps = array.array("q")
    amounts_cents = array.array("q")
    fp_keys = array.array("Q")
    cust_keys = array.array("Q")
    dev_keys = array.array("Q")
    ip_keys = array.array("Q")
    addr_keys = array.array("Q")

    sum_cents = 0
    sum_sq_cents = 0
    malformed_count = 0

    local_fp_seen: Set[int] = set()
    local_dup_candidates = 0

    lines = chunk_text.splitlines()
    for offset, line in enumerate(lines):
        if not line:
            continue
        parts = line.split(",")
        if len(parts) < 8:
            malformed_count += 1
            continue

        order_id = parts[0].strip()
        customer_id = parts[1].strip()
        product_id = parts[2].strip()
        ts_raw = parts[3].strip()
        amt_raw = parts[4].strip()
        device_hash = parts[5].strip()
        ip_hash = parts[6].strip()
        address_hash = parts[7].strip()

        if not order_id or not customer_id or not product_id:
            malformed_count += 1
            continue

        ts_epoch = _parse_timestamp_epoch(ts_raw)
        if ts_epoch is None:
            malformed_count += 1
            continue

        try:
            amount_val = float(amt_raw)
            if math.isnan(amount_val) or math.isinf(amount_val) or amount_val < 0:
                malformed_count += 1
                continue
            amt_c = int(round(amount_val * 100))
        except ValueError:
            malformed_count += 1
            continue

        fp_k = _hash64(f"{customer_id}|{product_id}|{amt_c}".encode("utf-8"), hash_iters)
        cust_k = _hash64(customer_id.encode("utf-8"), hash_iters)
        dev_k = _hash64(device_hash.encode("utf-8"), hash_iters) if (check_device and device_hash) else 0
        ip_k = _hash64(ip_hash.encode("utf-8"), hash_iters) if (check_ip and ip_hash) else 0
        addr_k = _hash64(address_hash.encode("utf-8"), hash_iters) if (check_address and address_hash) else 0

        if fp_k in local_fp_seen:
            local_dup_candidates += 1
        else:
            local_fp_seen.add(fp_k)

        idxs.append(start_idx + offset)
        timestamps.append(ts_epoch)
        amounts_cents.append(amt_c)
        fp_keys.append(fp_k)
        cust_keys.append(cust_k)
        dev_keys.append(dev_k)
        ip_keys.append(ip_k)
        addr_keys.append(addr_k)

        sum_cents += amt_c
        sum_sq_cents += amt_c * amt_c

    elapsed = time.perf_counter() - t_start

    return {
        "partition_id": partition_id,
        "worker_pid": worker_pid,
        "elapsed_sec": elapsed,
        "record_count": len(idxs),
        "malformed_count": malformed_count,
        "local_dup_candidates": local_dup_candidates,
        "sum_cents": sum_cents,
        "sum_sq_cents": sum_sq_cents,
        "idxs": idxs.tobytes(),
        "timestamps": timestamps.tobytes(),
        "amounts_cents": amounts_cents.tobytes(),
        "fp_keys": fp_keys.tobytes(),
        "cust_keys": cust_keys.tobytes(),
        "dev_keys": dev_keys.tobytes(),
        "ip_keys": ip_keys.tobytes(),
        "addr_keys": addr_keys.tobytes(),
    }

