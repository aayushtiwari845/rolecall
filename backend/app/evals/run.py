"""Run eval suites, store results in Postgres (shown on /evals) and in evals/results/."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from app.db import session_scope
from app.models import EvalRun

RESULTS = Path(__file__).resolve().parents[2] / "evals" / "results"


def _git_sha() -> str | None:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], text=True, timeout=5
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def run_suite(suite: str, use_llm: bool = True, **kw) -> dict:
    from app.evals import agent, extraction, recommendation, retrieval

    with session_scope() as s:
        if suite == "retrieval":
            res = retrieval.run(s, use_llm=use_llm, **kw)
        elif suite == "recommendation":
            res = recommendation.run(s, use_llm=use_llm, **kw)
        elif suite == "extraction":
            res = extraction.run(use_llm=use_llm)
        elif suite == "agent":
            res = agent.run(s)
        elif suite == "recsys":
            res = _recsys(s)
        else:
            raise ValueError(f"unknown suite {suite}")
        sha = _git_sha()
        for variant, metrics in res.items():
            s.add(
                EvalRun(
                    suite=suite,
                    variant=variant,
                    metrics=metrics,
                    config={"git_sha": sha, "use_llm": use_llm, **kw},
                )
            )
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{suite}.json").write_text(
        json.dumps(
            {
                "suite": suite,
                "run_at": datetime.now(UTC).isoformat(),
                "git_sha": sha,
                "results": res,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return res


PUBLISHED_SUITES = ("recsys", "retrieval", "recommendation", "extraction", "agent")


def publish_results(session) -> int:
    """Load the committed results (evals/results/<suite>.json) into the database so a
    fresh deployment's /evals page shows them. Each file is published once, dated when
    it actually ran."""
    from sqlalchemy import select

    added = 0
    for suite in PUBLISHED_SUITES:
        path = RESULTS / f"{suite}.json"
        if not path.exists():
            continue
        doc = json.loads(path.read_text(encoding="utf-8"))
        run_at = datetime.fromisoformat(doc["run_at"])
        stamp = {"git_sha": doc.get("git_sha"), "run_at": doc["run_at"], "published": True}
        seen = session.scalar(
            select(EvalRun.id).where(
                EvalRun.suite == suite, EvalRun.config["run_at"].astext == doc["run_at"]
            )
        )
        if seen:
            continue
        for variant, metrics in doc["results"].items():
            session.add(
                EvalRun(
                    suite=suite,
                    variant=variant,
                    metrics=metrics,
                    config=stamp,
                    created_at=run_at,
                )
            )
            added += 1
    session.commit()
    return added


def _recsys(session) -> dict:
    """Judged feed evaluation, hand-set v1 vs the released config, on both held-out sets:
    the test personas (informed earlier ship decisions) and the fresh personas (judged
    blind, used once for the pre-registered ranking decision)."""
    from app.evals.judged import load_personas
    from app.evals.recsys import Evaluator, compare
    from app.search.rank import Weights, load_config

    cfg = load_config()
    keep = (
        "ndcg@10",
        "p@10",
        "map",
        "bpref",
        "success@5",
        "violations@10",
        "ild@10",
        "companies@10",
        "stability_rbo",
        "judged@10",
        "latency_ms",
    )

    def row(r):
        out = {k: r.summary[k]["mean"] for k in keep if k in r.summary}
        out["ndcg@10_95ci"] = f"{r.summary['ndcg@10']['lo']:.3f}-{r.summary['ndcg@10']['hi']:.3f}"
        out["personas"] = len(r.per_persona)
        return out

    res = {}
    for split in ("test", "fresh"):
        personas = load_personas(split)
        # Each configuration ranks the candidates its own retrieval settings fetch.
        default = Evaluator(session, personas, retrieval=Weights()).evaluate(
            Weights(), latency=True
        )
        current = Evaluator(session, personas, retrieval=cfg).evaluate(cfg, latency=True)
        res[f"{split}_hand_set_v1"] = row(default)
        res[f"{split}_released"] = row(current)
        res[f"{split}_released"]["p_value_vs_v1"] = compare(default, current)["ndcg@10"]["p_value"]
    return res
