"""Configurable rule thresholds, scoring weights, and pipeline settings."""

from dataclasses import asdict, dataclass
from typing import Any, Dict


@dataclass(frozen=True)
class DetectionConfig:
    """Transparent, configurable rule parameters matching Section 7 of the proposal."""

    # Rule 1: Possible duplicate
    duplicate_window_seconds: int = 120
    duplicate_points: int = 40

    # Rule 2: Rapid order burst
    burst_window_seconds: int = 600
    burst_min_orders: int = 3
    burst_points: int = 25

    # Rule 3: Shared identifier (device_id_hash, ip_hash, address_hash)
    shared_min_customers: int = 2
    check_shared_device: bool = True
    check_shared_ip: bool = True
    check_shared_address: bool = True
    shared_identifier_points: int = 20

    # Rule 4: Unusual amount
    amount_threshold: float = 1500.0
    use_statistical_outlier: bool = True
    outlier_z_score: float = 2.5
    unusual_amount_points: int = 15

    # Priority classification thresholds
    high_priority_threshold: int = 50
    review_priority_threshold: int = 25

    # Privacy-preserving fingerprint hashing rounds (PBKDF2/SHA-256 canonicalization)
    # Kept lightweight (1 = single SHA-256 pass) by default; configurable for workload testing
    hash_iterations: int = 1

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any] | None) -> "DetectionConfig":
        if not data:
            return cls()
        valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid_fields and v is not None}
        return cls(**filtered)


TEAM_INFO = {
    "project_title": "Parallel E-commerce Fraud & Duplicate Order Detection",
    "subtitle": "A multi-process system for identifying suspicious order patterns and measuring parallel performance",
    "course": "Parallel & Distributed Computing (PDC)",
    "date": "October 2026",
    "members": [
        {"name": "Muhammad Ali", "student_id": "20231-35259"},
        {"name": "Sohaib Ali Qadri", "student_id": "20221-33298"},
        {"name": "Soahaib Sheikh", "student_id": "20221-33285"},
    ],
    "disclaimer": (
        "Educational decision-support prototype only. Flagged orders represent leads for "
        "human review, not definitive fraud verdicts or automated payment blocks."
    ),
}

