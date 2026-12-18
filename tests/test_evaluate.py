"""The eval set is sound, and the eval counts honestly (fake OpenRouter, no spend)."""

import json
import shutil
from pathlib import Path

import pytest

from lead_agent.evaluate import ModelReport, band, evaluate, load_eval_set
from lead_agent.settings import load_settings

from test_pipeline import FIT, JSON, _fast_project, _rows, fake_openrouter, test_db  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


def test_eval_set_has_20_firms_covering_every_band_for_each_brief():
    evalset = load_eval_set(ROOT)
    assert len(evalset.firm) == 20
    for brief in evalset.briefs:
        assert {f.label for f in evalset.firm if f.brief == brief} == {"good", "partial", "poor"}


@pytest.mark.parametrize(
    ("score", "name"), [(100, "good"), (80, "good"), (79, "partial"), (50, "partial"), (49, "poor")]
)
def test_band_edges(score, name):
    assert band(score) == name


def test_metrics_count_misses_and_invalid_replies():
    def row(label, band_, score, bad=()):
        return {"label": label, "band": band_, "fit_score": score, "bad": list(bad)} | {
            "cost_usd": 0.001,
            "latency_ms": 2000,
        }

    report = ModelReport("m/x", total=5)
    report.results = [
        row("good", "good", 90),
        row("good", "poor", 10),  # serious
        row("partial", "good", 85, bad=["invalid once"]),  # wrong, not serious
        row("poor", None, None, bad=["a", "b"]),  # never valid: neither right nor serious
    ]
    report.spent_usd = 0.004
    m = report.metrics()
    assert (m["judged"], m["total"]) == (4, 5)
    assert (m["valid_first_try"], m["valid"]) == (2, 3)
    assert (m["band_correct"], m["serious_misses"]) == (1, 1)
    assert m["cost_per_1000"] == pytest.approx(1.0)


def test_evaluate_records_calls_and_stops_honestly(tmp_path, monkeypatch, test_db):  # noqa: F811
    broke = (402, JSON, json.dumps({"error": {"code": 402, "message": "no credit"}}))
    with fake_openrouter(score=[FIT, FIT, broke]) as router:
        _fast_project(tmp_path, monkeypatch, router.base)
        shutil.copytree(ROOT / "evals", tmp_path / "evals")
        monkeypatch.setenv("LEAD_DB_URL", test_db)
        settings = load_settings(tmp_path)
        evalset = load_eval_set(settings.root)
        report = evaluate(settings, "vendor/model-1", evalset, echo=lambda s: None, workers=1)
    assert "out_of_credit" in report.stopped
    assert report.metrics()["judged"] == 2 and report.metrics()["total"] == 20
    rows = _rows(test_db, "SELECT purpose, model, run_id FROM llm_calls")
    assert rows == [("eval", "vendor/model-1", None)] * 3
    # The label and its explanation must never reach the model.
    sent = json.dumps([body for _, _, body in router.posted])
    assert evalset.firm[0].why not in sent and '"label"' not in sent
    assert json.loads(Path(report.report_file).read_text())["metrics"]["judged"] == 2


def test_parallel_eval_judges_every_firm_once_in_file_order(tmp_path, monkeypatch, test_db):  # noqa: F811
    with fake_openrouter() as router:
        _fast_project(tmp_path, monkeypatch, router.base)
        monkeypatch.setenv("LEAD_DB_URL", test_db)
        evalset = load_eval_set(ROOT)
        report = evaluate(load_settings(tmp_path), "vendor/m-1", evalset, echo=lambda s: None)
    assert [r["domain"] for r in report.results] == [f.domain for f in evalset.firm]
    assert len(router.posted) == 20 and report.stopped is None
    assert report.metrics()["cost_usd"] == pytest.approx(20 * 0.0002)


def test_parallel_workers_cannot_pass_the_total_limit_together(tmp_path, monkeypatch, test_db):  # noqa: F811
    """$0.97 already spent leaves $0.03. Each call costs $0.01, so 3 calls, never a 4th."""
    with fake_openrouter(usage=0.97, cost=0.01) as router:
        _fast_project(tmp_path, monkeypatch, router.base)
        monkeypatch.setenv("LEAD_DB_URL", test_db)
        report = evaluate(load_settings(tmp_path), "v/m-1", load_eval_set(ROOT), lambda s: None)
    assert len(router.posted) <= 3 and report.spent_usd <= 0.0301
    assert "spend_cap" in report.stopped


def test_eval_cost_matches_the_call_log(tmp_path, monkeypatch, test_db):  # noqa: F811
    """Retries, invalid replies and abandoned firms all count towards the reported cost."""
    broke = (402, JSON, json.dumps({"error": {"code": 402, "message": "no credit"}}))
    with fake_openrouter(score=["bad", FIT, "bad", broke]) as router:
        _fast_project(tmp_path, monkeypatch, router.base)
        monkeypatch.setenv("LEAD_DB_URL", test_db)
        settings = load_settings(tmp_path)
        report = evaluate(settings, "v/m-1", load_eval_set(ROOT), lambda s: None, workers=1)
    [(logged,)] = _rows(test_db, "SELECT sum(cost_usd)::float FROM llm_calls")
    assert report.metrics()["cost_usd"] == pytest.approx(logged) == pytest.approx(0.0006)
