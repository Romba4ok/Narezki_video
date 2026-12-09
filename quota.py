"""How many clips are owed right now so that every day gets `daily_slots` posts even when GitHub skips or delays cron runs.
Stdlib only: the workflow runs it before installing anything and skips the heavy steps when it prints due=0.
python quota.py -> prints `due=N` (and writes it to $GITHUB_OUTPUT)."""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent
POSTED = ("draft", "queue", "now")


def due(state, cfg, now):
    """Slots of today (local time) that have already started minus today's posts, never below 0. Failed/rejected clips do not count as posts."""
    local = now + timedelta(hours=cfg["tz_offset"])
    started = sum(1 for h in cfg["daily_slots"] if h <= local.hour)
    today = local.date()
    posted = sum(1 for v in state.values() if v.get("status") in POSTED
                 and (datetime.fromisoformat(v["at"]) + timedelta(hours=cfg["tz_offset"])).date() == today)
    return max(started - posted, 0)


if __name__ == "__main__":
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    state_file = ROOT / "state.json"
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    line = f"due={due(state, cfg, datetime.now(timezone.utc))}"
    print(line)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(line + "\n")
