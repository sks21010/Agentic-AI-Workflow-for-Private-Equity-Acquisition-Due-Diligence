"""Append-only operational metrics for Tier A runs."""

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

METRICS_FILE = Path(__file__).resolve().parent / "parsed" / "tier_a_metrics.jsonl"
_LOCK = threading.Lock()


def record_metrics(log_path=None, **values):
    target = Path(log_path) if log_path else METRICS_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    record = {"timestamp": datetime.now(timezone.utc).isoformat(), **values}
    with _LOCK, target.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")