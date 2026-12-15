"""Synthetic order dataset generator and CSV validator/loader.

Matches Section 8 (Step 1) and Section 9 (Data Fields and Privacy) of the proposal:
- Generates realistic normal e-commerce transactions plus deliberately planted
  suspicious patterns (duplicate orders, rapid bursts, shared identifiers,
  unusual amounts, and combined high-risk rings).
- Intentionally shuffles rows so related suspicious records span multiple
  partitions, rigorously exercising Stage 2 global aggregation.
- Validates uploaded CSV files, handles missing values, and normalizes headers.
"""

from __future__ import annotations

import csv
import hashlib
import io
import random
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

REQUIRED_COLUMNS = [
    "order_id",
    "customer_id",
    "product_id",
    "order_timestamp",
    "amount",
    "device_id_hash",
    "address_hash",
]

OPTIONAL_COLUMNS = [
    "ip_hash",
    "synthetic_label",
]

STANDARD_HEADER = [
    "order_id",
    "customer_id",
    "product_id",
    "order_timestamp",
    "amount",
    "device_id_hash",
    "ip_hash",
    "address_hash",
    "synthetic_label",
]


@dataclass
class ValidationReport:
    total_raw_rows: int
    valid_rows: int
    dropped_rows: int
    missing_values_filled: int
    has_synthetic_labels: bool
    has_ip_hash: bool
    warnings: List[str]
    columns_detected: List[str]

    def to_dict(self) -> Dict:
        return asdict(self)


def _short_hash(prefix: str, seed_text: str) -> str:
    digest = hashlib.sha256(seed_text.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def generate_synthetic_dataset(
    num_orders: int = 20000,
    anomaly_ratio: float = 0.06,
    seed: int = 42,
    shuffle_cross_partition: bool = True,
) -> Tuple[str, Dict[str, int]]:
    """Generate a reproducible synthetic CSV dataset with planted suspicious cases.

    Args:
        num_orders: Total number of order records to generate (100 .. 500,000).
        anomaly_ratio: Approximate fraction of orders belonging to planted suspicious patterns.
        seed: Random seed for reproducibility.
        shuffle_cross_partition: If True, shuffles rows so linked orders span partitions.

    Returns:
        (csv_text, planted_counts)
    """
    num_orders = max(100, min(int(num_orders), 500000))
    anomaly_ratio = max(0.01, min(float(anomaly_ratio), 0.35))
    rng = random.Random(seed)

    base_time = datetime(2026, 10, 1, 8, 0, 0)
    span_seconds = 30 * 24 * 3600  # 30 days of order history

    # Pre-generate clean pools of pseudonymous customer tokens so normal customers
    # have unique device/IP/address hashes and don't accidentally trigger shared-ID rules.
    num_normal_customers = max(500, int(num_orders * 0.72))
    num_products = 250
    products = [f"PROD-{i:04d}" for i in range(1, num_products + 1)]

    # Precompute normal customer profiles lazily for speed
    def make_customer_profile(cid_num: int) -> Tuple[str, str, str, str]:
        cid = f"CUST-{cid_num:06d}"
        # Fast deterministic hex tokens (privacy-safe hashes)
        h = f"{cid_num * 2654435761 & 0xFFFFFFFFFFFF:012x}"
        return cid, f"dev_{h}", f"ip_{h[::-1]}", f"addr_{h[4:]}{h[:4]}"

    rows: List[str] = []
    order_counter = 1

    def next_oid() -> str:
        nonlocal order_counter
        oid = f"ORD-{order_counter:07d}"
        order_counter += 1
        return oid

    def fmt_ts(offset_sec: int) -> str:
        return (base_time + timedelta(seconds=offset_sec)).strftime("%Y-%m-%dT%H:%M:%S")

    target_anomalies = max(16, int(num_orders * anomaly_ratio))
    planted_counts = {
        "possible_duplicate": 0,
        "rapid_burst": 0,
        "shared_identifier": 0,
        "unusual_amount": 0,
        "combined_high_risk": 0,
        "normal": 0,
    }

    # Reserve dedicated customer ID range for planted scenarios so labels are crisp
    planted_cust_base = num_normal_customers + 10000

    # Budget distribution across the 5 planted scenarios
    dup_budget = max(4, int(target_anomalies * 0.24))
    burst_budget = max(4, int(target_anomalies * 0.22))
    shared_budget = max(4, int(target_anomalies * 0.20))
    amount_budget = max(2, int(target_anomalies * 0.14))
    combined_budget = max(4, target_anomalies - (dup_budget + burst_budget + shared_budget + amount_budget))

    # 1) Planted Possible Duplicates (pairs within 5-90s, same customer, product, amount)
    num_dup_pairs = max(1, dup_budget // 2)
    for i in range(num_dup_pairs):
        cid, dev, ip, addr = make_customer_profile(planted_cust_base + i)
        prod = rng.choice(products)
        amt = round(rng.uniform(35.0, 420.0), 2)
        t0 = rng.randint(0, span_seconds - 200)
        delta = rng.randint(4, 85)
        rows.append(f"{next_oid()},{cid},{prod},{fmt_ts(t0)},{amt:.2f},{dev},{ip},{addr},possible_duplicate")
        rows.append(f"{next_oid()},{cid},{prod},{fmt_ts(t0 + delta)},{amt:.2f},{dev},{ip},{addr},possible_duplicate")
        planted_counts["possible_duplicate"] += 2
    planted_cust_base += num_dup_pairs + 10

    # 2) Planted Rapid Order Bursts (4-6 orders from same customer within 2-7 minutes, distinct products)
    burst_added = 0
    burst_idx = 0
    while burst_added < burst_budget:
        burst_size = rng.randint(4, 6)
        cid, dev, ip, addr = make_customer_profile(planted_cust_base + burst_idx)
        burst_idx += 1
        t0 = rng.randint(0, span_seconds - 500)
        chosen_prods = rng.sample(products, burst_size)
        for k in range(burst_size):
            t_k = t0 + k * rng.randint(20, 70)
            amt = round(rng.uniform(25.0, 320.0), 2)
            rows.append(f"{next_oid()},{cid},{chosen_prods[k]},{fmt_ts(t_k)},{amt:.2f},{dev},{ip},{addr},rapid_burst")
            burst_added += 1
            planted_counts["rapid_burst"] += 1
    planted_cust_base += burst_idx + 10

    # 3) Planted Shared Identifiers (2-4 distinct customers sharing device_id_hash or address_hash)
    shared_added = 0
    ring_idx = 0
    while shared_added < shared_budget:
        ring_size = rng.randint(2, 4)
        shared_dev = _short_hash("dev", f"shared-ring-dev-{seed}-{ring_idx}")
        shared_addr = _short_hash("addr", f"shared-ring-addr-{seed}-{ring_idx}")
        share_type = ring_idx % 3  # 0: shared device, 1: shared address, 2: both
        ring_idx += 1
        for k in range(ring_size):
            cid, dev, ip, addr = make_customer_profile(planted_cust_base)
            planted_cust_base += 1
            use_dev = shared_dev if share_type in (0, 2) else dev
            use_addr = shared_addr if share_type in (1, 2) else addr
            prod = rng.choice(products)
            amt = round(rng.uniform(40.0, 380.0), 2)
            t0 = rng.randint(0, span_seconds - 100)
            rows.append(f"{next_oid()},{cid},{prod},{fmt_ts(t0)},{amt:.2f},{use_dev},{ip},{use_addr},shared_identifier")
            shared_added += 1
            planted_counts["shared_identifier"] += 1
    planted_cust_base += 10

    # 4) Planted Unusual Amounts (far above normal ~$120 distribution and $1500 threshold)
    for i in range(amount_budget):
        cid, dev, ip, addr = make_customer_profile(planted_cust_base + i)
        prod = rng.choice(products)
        amt = round(rng.uniform(1850.0, 4950.0), 2)
        t0 = rng.randint(0, span_seconds - 100)
        rows.append(f"{next_oid()},{cid},{prod},{fmt_ts(t0)},{amt:.2f},{dev},{ip},{addr},unusual_amount")
        planted_counts["unusual_amount"] += 1
    planted_cust_base += amount_budget + 10

    # 5) Planted Combined High-Risk Cases (trigger multiple rules -> High Priority >= 50)
    combined_added = 0
    comb_idx = 0
    while combined_added < combined_budget:
        shared_dev = _short_hash("dev", f"highrisk-dev-{seed}-{comb_idx}")
        shared_ip = _short_hash("ip", f"highrisk-ip-{seed}-{comb_idx}")
        comb_idx += 1
        # Account A places duplicate high-value order + rapid burst on shared device
        cid_a, _, _, addr_a = make_customer_profile(planted_cust_base)
        cid_b, _, _, addr_b = make_customer_profile(planted_cust_base + 1)
        planted_cust_base += 2

        t0 = rng.randint(0, span_seconds - 600)
        prod_hi = rng.choice(products)
        hi_amt = round(rng.uniform(1900.0, 3600.0), 2)

        # Duplicate high-amount pair on shared device
        rows.append(f"{next_oid()},{cid_a},{prod_hi},{fmt_ts(t0)},{hi_amt:.2f},{shared_dev},{shared_ip},{addr_a},combined_high_risk")
        rows.append(f"{next_oid()},{cid_a},{prod_hi},{fmt_ts(t0 + rng.randint(8, 55))},{hi_amt:.2f},{shared_dev},{shared_ip},{addr_a},combined_high_risk")
        # Third order completing burst
        rows.append(f"{next_oid()},{cid_a},{rng.choice(products)},{fmt_ts(t0 + rng.randint(90, 210))},{round(rng.uniform(90.0, 350.0), 2):.2f},{shared_dev},{shared_ip},{addr_a},combined_high_risk")
        # Second account using same device & IP
        rows.append(f"{next_oid()},{cid_b},{rng.choice(products)},{fmt_ts(t0 + rng.randint(15, 300))},{round(rng.uniform(1650.0, 2900.0), 2):.2f},{shared_dev},{shared_ip},{addr_b},combined_high_risk")

        combined_added += 4
        planted_counts["combined_high_risk"] += 4

    # 6) Fill remainder with realistic normal orders (well spaced in time, normal amounts $15-$450)
    remaining = max(0, num_orders - len(rows))
    # Spread each normal customer's orders across well-separated day slots so they don't falsely burst/duplicate
    cust_last_slot: Dict[int, int] = {}
    for _ in range(remaining):
        cid_num = rng.randint(1, num_normal_customers)
        cid, dev, ip, addr = make_customer_profile(cid_num)
        prod = rng.choice(products)
        # Skewed realistic order value between $12 and $480
        amt = round(12.0 + (rng.random() ** 1.6) * 468.0, 2)

        # Ensure repeat orders from same normal customer are at least 2 hours apart
        prev_t = cust_last_slot.get(cid_num)
        if prev_t is None:
            t0 = rng.randint(0, span_seconds // 2)
        else:
            t0 = prev_t + rng.randint(7200, 172800)
            if t0 >= span_seconds:
                t0 = rng.randint(0, span_seconds - 100)
        cust_last_slot[cid_num] = t0

        rows.append(f"{next_oid()},{cid},{prod},{fmt_ts(t0)},{amt:.2f},{dev},{ip},{addr},normal")
        planted_counts["normal"] += 1

    # Trim if slightly over num_orders due to block insertions
    if len(rows) > num_orders:
        rows = rows[:num_orders]

    if shuffle_cross_partition:
        rng.shuffle(rows)

    header_line = ",".join(STANDARD_HEADER)
    csv_text = header_line + "\n" + "\n".join(rows) + "\n"
    return csv_text, planted_counts


def validate_and_prepare_csv(csv_text: str) -> Tuple[List[str], List[str], ValidationReport]:
    """Validate CSV headers and perform light pre-check, returning canonical lines for workers.

    Heavy per-record parsing, timestamp normalization, and SHA-256 fingerprinting happen
    inside Stage 1 workers (or the sequential loop) so parallel workers do the real work.
    Here the Data Loader validates schema integrity and splits into normalized rows.
    """
    if not csv_text or not csv_text.strip():
        raise ValueError("Uploaded CSV is empty.")

    lines = csv_text.splitlines()
    if len(lines) < 2:
        raise ValueError("CSV must contain a header row and at least one order record.")

    # Parse header via csv.reader to handle quotes/BOM safely
    raw_header_line = lines[0].lstrip("\ufeff")
    header_cols = [c.strip().lower() for c in next(csv.reader([raw_header_line]))]

    missing_required = [c for c in REQUIRED_COLUMNS if c not in header_cols]
    if missing_required:
        raise ValueError(
            f"Missing required column(s): {', '.join(missing_required)}. "
            f"Required columns: {', '.join(REQUIRED_COLUMNS)}"
        )

    warnings: List[str] = []
    has_ip = "ip_hash" in header_cols
    has_labels = "synthetic_label" in header_cols

    if not has_ip:
        warnings.append("Optional column 'ip_hash' not found; shared-IP checks will be skipped for missing values.")
    if not has_labels:
        warnings.append("No 'synthetic_label' column present; precision/recall metrics will be shown as N/A.")

    # Check if columns are already in exact STANDARD_HEADER order for zero-overhead fast path
    data_lines: List[str] = []
    dropped = 0
    missing_filled = 0

    if header_cols == STANDARD_HEADER:
        for line in lines[1:]:
            if line.strip():
                data_lines.append(line)
            else:
                dropped += 1
    else:
        # Reorder/normalize columns into STANDARD_HEADER order once at ingestion
        col_idx = {name: i for i, name in enumerate(header_cols)}
        reader = csv.reader(lines[1:])
        for row in reader:
            if not row or all(not cell.strip() for cell in row):
                dropped += 1
                continue
            out_fields: List[str] = []
            for std_col in STANDARD_HEADER:
                idx = col_idx.get(std_col)
                if idx is not None and idx < len(row):
                    val = row[idx].strip()
                    if not val and std_col in ("device_id_hash", "ip_hash", "address_hash"):
                        missing_filled += 1
                    out_fields.append(val)
                else:
                    out_fields.append("")
            data_lines.append(",".join(out_fields))

    if not data_lines:
        raise ValueError("CSV contained no valid data rows after removing blank lines.")

    report = ValidationReport(
        total_raw_rows=len(lines) - 1,
        valid_rows=len(data_lines),
        dropped_rows=dropped,
        missing_values_filled=missing_filled,
        has_synthetic_labels=has_labels,
        has_ip_hash=has_ip,
        warnings=warnings,
        columns_detected=header_cols,
    )
    return STANDARD_HEADER, data_lines, report

