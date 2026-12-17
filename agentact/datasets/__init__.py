"""Public datasets AgentAct can load into your databases, so you can try it on real data.

  python -m agentact.cli load-public criteo --into duckdb:///$PWD/data/public/criteo.duckdb \\
      --into postgres://admin@localhost:5432/criteo?password_env=PGPASSWORD --readonly-user agentact_ro

The source file is downloaded once into data/raw/ (gitignored), checked against its
published sha256, rolled up in DuckDB, then written into every target.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb

from . import criteo, targets

DATASETS = {"criteo": criteo}
ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CACHE = ROOT / "data" / "raw"


def last_full_hour() -> datetime:
    """The hour before now (UTC, naive): loaded data ends there, so 'the last two hours' have data."""
    return datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0, tzinfo=None) - timedelta(hours=1)


def load(name: str, urls: list[str], cache_dir: Path = DEFAULT_CACHE, source: Path | None = None,
         end: datetime | None = None, readonly: tuple[str, str] | None = None, progress: bool = True) -> list[str]:
    """Load dataset `name` into every URL; returns one line per target. Raises on the first failure."""
    ds = DATASETS.get(name)
    if ds is None:
        raise targets.TargetError(f"unknown dataset {name!r}; available: {', '.join(DATASETS)}")
    if readonly:
        targets.check_readonly(*readonly)
    for url in urls:  # check every URL before the download, not after
        if targets.Target(url).scheme not in targets.WRITERS:
            raise targets.TargetError(f"unknown target {url.split(':', 1)[0]}://; use one of "
                                      f"{', '.join(sorted(targets.WRITERS))}")
    rollup = ds.rollup(Path(cache_dir), source=source, progress=progress)
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    try:
        ds.facts(con, rollup, end or last_full_hour())
        return [targets.write(con, url, readonly) for url in urls]
    finally:
        con.close()
