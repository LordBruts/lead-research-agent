"""Compare models on the hand-labelled eval set (evals/firms.toml, made-up firms only).

The eval goes through the same prompt, validation, retry and spend-guard code as a real
run, so its numbers describe the real scorer. Raw replies go to llm_calls (purpose
'eval'); a JSON report per model goes to .tmp/eval/.

What is measured, per model: valid output rate (first try, and after the one retry),
how often the score lands in the labelled band, serious misses (a good firm scored as
poor, or the reverse), cost and latency.
"""

from __future__ import annotations

import json
import statistics
import threading
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import db
from .checks import scrub
from .llm import LLMError
from .pipeline import Scorer, StageFailure
from .score import SCORE_SCHEMA, FitScore, ask_validated, score_messages
from .settings import Settings

Band = Literal["good", "partial", "poor"]


def band(score: int) -> Band:
    """The same cut-offs as the score bands in score.SCORE_SYSTEM."""
    return "good" if score >= 80 else "partial" if score >= 50 else "poor"


class Firm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brief: str
    label: Band
    why: str
    name: str
    domain: str = Field(pattern=r"\.example$")  # reserved: can never be a real company
    services: list[str]
    city: str | None = None
    region: str | None = None
    country: str | None = None
    size_hint: str | None = None
    employees: int | None = None
    employees_source: Literal["json-ld", "text"] | None = None
    description: str
    text: str

    def profile(self) -> dict:
        """The shape the extractor produces, so the scorer sees what it sees in a run."""
        return {
            "name": self.name,
            "domain": self.domain,
            "services": self.services,
            "location": {
                "city": self.city,
                "region": self.region,
                "country": self.country,
                "postcode": None,
            },
            "size_hint": self.size_hint,
            "employees_estimate": self.employees,
            "sources": {"employees_estimate": self.employees_source} if self.employees else {},
            "description": self.description,
            "text_excerpt": self.text,
        }


class EvalSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    briefs: dict[str, str]
    firm: list[Firm] = Field(min_length=1)

    @model_validator(mode="after")
    def _consistent(self) -> EvalSet:
        if unknown := {f.brief for f in self.firm} - self.briefs.keys():
            raise ValueError(f"unknown brief(s): {sorted(unknown)}")
        if len({f.domain for f in self.firm}) != len(self.firm):
            raise ValueError("duplicate domains in the eval set")
        return self


def load_eval_set(root: Path) -> EvalSet:
    with open(root / "evals" / "firms.toml", "rb") as fh:
        return EvalSet.model_validate(tomllib.load(fh))


@dataclass
class ModelReport:
    model: str
    total: int
    results: list[dict] = field(default_factory=list)  # one per firm that was judged
    spent_usd: float = 0.0  # every attempt, including failed and abandoned ones
    stopped: str | None = None  # why the model didn't get through the whole set
    report_file: str | None = None

    def _count(self, test: Callable[[dict], bool]) -> int:
        return sum(1 for r in self.results if test(r))

    def metrics(self) -> dict:
        """Counts are out of `judged`, so a run that stopped early can't look complete."""
        n = len(self.results)
        cost = self.spent_usd
        return {
            "judged": n,
            "total": self.total,
            "valid_first_try": self._count(lambda r: r["fit_score"] is not None and not r["bad"]),
            "valid": self._count(lambda r: r["fit_score"] is not None),
            "band_correct": self._count(lambda r: r["band"] == r["label"]),
            "serious_misses": self._count(lambda r: {r["band"], r["label"]} == {"good", "poor"}),
            "cost_usd": cost,
            "cost_per_1000": 1000 * cost / n if n else None,
            "median_latency_s": (
                statistics.median(r["latency_ms"] for r in self.results) / 1000 if n else None
            ),
        }


def evaluate(
    settings: Settings,
    model: str,
    evalset: EvalSet,
    echo: Callable[[str], None] = print,
    workers: int = 4,
) -> ModelReport:
    """Score every firm with one model. Spends real credit, under the run spend guard.

    Firms are scored `workers` at a time (each call is independent). The first LLMError
    stops new calls; firms not judged are reported as such, never guessed.
    """
    report = ModelReport(model=model, total=len(evalset.firm))
    halt = threading.Event()

    def judge(firm: Firm) -> dict | None:
        if halt.is_set():
            return None
        records: list[dict] = []

        def log(record, valid):
            records.append(record)
            return db.add_llm_call(conn, None, firm.domain, "eval", record, valid)

        try:
            judged = ask_validated(
                scorer.router,
                model,
                score_messages(evalset.briefs[firm.brief], firm.profile()),
                "fit_score",
                SCORE_SCHEMA,
                FitScore,
                settings.config.scoring.invalid_output_retries,
                on_attempt=log,
            )
        except LLMError as exc:
            halt.set()
            report.stopped = report.stopped or scrub(f"{exc.kind}: {exc}", settings)
            return None
        value = judged.value
        return {
            "domain": firm.domain,
            "brief": firm.brief,
            "label": firm.label,
            "band": band(value.fit_score) if value else None,
            "fit_score": value.fit_score if value else None,
            "confidence": value.confidence if value else None,
            "reason": value.reason if value else None,
            "bad": judged.problems,
            "cost_usd": judged.cost_usd,
            "latency_ms": sum(r["latency_ms"] for r in records),
        }

    # psycopg connections are safe to share between threads (each query takes a lock).
    with db.connect(settings) as conn, ThreadPoolExecutor(max_workers=workers) as pool:
        scorer = Scorer.open(settings, conn, echo)
        if scorer.router is None:
            raise StageFailure(f"eval not started: {scorer.refusal}")
        for result in pool.map(judge, evalset.firm):  # results come back in file order
            if result is None:
                continue
            report.results.append(result)
            score = "INVALID" if result["fit_score"] is None else result["fit_score"]
            mark = "  " if result["band"] == result["label"] else "x "
            echo(f"  {mark}{result['domain']:<26} label {result['label']:<8} score {score}")
        report.spent_usd = scorer.router.budget.spent_usd
        if over := scorer.router.budget.over_cap():
            echo(f"  WARNING: {over}")
    out = settings.root / ".tmp" / "eval"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{datetime.now():%Y%m%d-%H%M%S}-{model.replace('/', '_')}.json"
    path.write_text(json.dumps({"metrics": report.metrics(), **asdict(report)}, indent=1))
    report.report_file = str(path)
    return report
