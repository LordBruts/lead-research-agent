"""READ stage, the pipeline side: hand sites to the Scrapy worker process, collect results.

See crawl_worker.py for why the crawl runs in a child process and how politeness is
enforced. This module guarantees the "no silent drops" rule for the stage: every site
sent in comes back with an outcome, even if the worker crashes or forgets one.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .settings import Settings


@dataclass
class CrawlResult:
    pages: list[dict] = field(default_factory=list)
    # domain -> {"state": "read" | "skipped", "reason": str | None, "detail": str | None}
    outcomes: dict[str, dict] = field(default_factory=dict)
    stats: dict = field(default_factory=dict)
    log_files: list[Path] = field(default_factory=list)

    @property
    def log_file(self) -> Path | None:
        return self.log_files[0] if self.log_files else None


def worker_options(settings: Settings, log_file: Path | None) -> dict:
    c = settings.config.crawl
    return {
        "user_agent": settings.config.agent.user_agent,
        "max_pages_per_site": c.max_pages_per_site,
        "download_delay_s": c.download_delay_s,
        "download_timeout_s": c.download_timeout_s,
        "concurrent_sites": c.concurrent_sites,
        "max_page_bytes": c.max_page_bytes,
        "max_text_chars_per_page": c.max_text_chars_per_page,
        "http_cache_hours": c.http_cache_hours,
        "cache_dir": str(settings.root / ".tmp" / "httpcache"),
        "use_playwright": c.use_playwright,
        "playwright_min_text_chars": c.playwright_min_text_chars,
        "follow_links": c.follow_links.model_dump(),
        "log_file": str(log_file) if log_file else None,
    }


# Sites per worker process. A crawler that hangs or crashes costs one batch, not the run.
BATCH_SIZE = 40


def batch_timeout(settings: Settings, n_sites: int) -> float:
    """A generous upper bound for one batch; it only exists to stop a hung crawler.

    Each site needs robots.txt, a homepage (maybe twice, with the browser) and up to
    max_pages_per_site-1 sub-pages, one at a time, each up to the download timeout plus
    the delay. Sites run concurrent_sites at a time.
    """
    c = settings.config.crawl
    per_site = (c.max_pages_per_site + 2) * (c.download_timeout_s + c.download_delay_s + 5)
    waves = math.ceil(n_sites / max(1, c.concurrent_sites))
    return 120 + waves * per_site


def crawl_sites(
    settings: Settings,
    sites: list[dict],
    label: str = "crawl",
    options_override: dict | None = None,
    timeout_s: float | None = None,
) -> CrawlResult:
    """Crawl `sites` ([{"domain", "home_url"}]) and return pages plus one outcome per site."""
    result = CrawlResult()
    for i in range(0, len(sites), BATCH_SIZE):
        batch = sites[i : i + BATCH_SIZE]
        part = _crawl_batch(
            settings,
            batch,
            f"{label}-b{i // BATCH_SIZE + 1}",
            options_override,
            timeout_s or batch_timeout(settings, len(batch)),
        )
        result.pages += part.pages
        result.outcomes.update(part.outcomes)
        for k, v in part.stats.items():
            result.stats[k] = result.stats.get(k, 0) + v if isinstance(v, int) else v
        result.log_files += part.log_files
    return result


def _crawl_batch(
    settings: Settings,
    sites: list[dict],
    label: str,
    options_override: dict | None,
    timeout_s: float,
) -> CrawlResult:
    work = settings.root / ".tmp" / "crawl"
    logs = settings.root / ".tmp" / "logs"
    work.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    tag = f"{label}-{uuid.uuid4().hex[:8]}"
    in_path, out_path, log_file = (
        work / f"{tag}.in.json",
        work / f"{tag}.out.json",
        logs / f"{tag}.log",
    )

    options = {**worker_options(settings, log_file), **(options_override or {})}
    in_path.write_text(json.dumps({"sites": sites, "options": options}))
    env = {**os.environ, "PYTHONWARNINGS": "ignore"}
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "lead_agent.crawl_worker", str(in_path), str(out_path)],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
        )
        crashed = proc.returncode != 0 or not out_path.exists()
        detail = (proc.stderr or "").strip().splitlines()[-1:] if crashed else []
    except subprocess.TimeoutExpired:
        crashed, detail = True, [f"crawler exceeded {timeout_s:.0f}s and was stopped"]

    result = CrawlResult(log_files=[log_file])
    if not crashed:
        data = json.loads(out_path.read_text())
        result.pages, result.outcomes, result.stats = data["pages"], data["outcomes"], data["stats"]

    # No silent drops: any site without an outcome is recorded as a crawl error.
    # `stopped`: the crawler crashed or ran out of time, so the site itself may be fine
    # (list and grid runs read such sites again later; see pipeline._read).
    for site in sites:
        outcome = result.outcomes.get(site["domain"])
        if not outcome or outcome.get("state") not in ("read", "skipped"):
            why = "; ".join(detail) or "crawler returned no outcome for this site"
            result.outcomes[site["domain"]] = {
                "state": "skipped",
                "reason": "crawl_error",
                "detail": why[:500],
                "stopped": crashed,
                **({"page_errors": outcome["page_errors"]} if outcome else {}),
            }
    in_path.unlink(missing_ok=True)
    out_path.unlink(missing_ok=True)
    return result
