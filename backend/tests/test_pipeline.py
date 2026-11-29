"""Ingestion safety: a board that suddenly lists nothing must not close its roles."""

from __future__ import annotations

import pytest
from sqlalchemy import delete, func, select

from app.ingest.pipeline import suspicious_drop, upsert_jobs
from app.ingest.types import FetchResult, RawJob


@pytest.mark.parametrize(
    "was_open,listed,expected",
    [
        (0, 0, False),  # a new or empty board
        (3, 0, False),  # too small to judge
        (40, 0, True),
        (40, 5, True),
        (40, 30, False),
        (10, 2, False),  # exactly 20% is a plausible clear-out
    ],
)
def test_suspicious_drop(was_open, listed, expected):
    assert suspicious_drop(was_open, listed) is expected


def _jobs(n: int) -> list[RawJob]:
    return [
        RawJob(
            source_kind="greenhouse",
            source_job_id=f"pipe-{i}",
            company_name="Acme",
            title=f"Backend Engineer {i}",
            url=f"https://example.com/{i}",
            location_raw="Bengaluru, India",
            description_text="Build Python and PostgreSQL services for payments. " * 4,
        )
        for i in range(n)
    ]


def test_an_emptied_board_keeps_its_roles_open(db_url):
    from app.db import session_scope
    from app.models import CompanySource, Job

    with session_scope() as s:
        s.execute(delete(Job).where(Job.source_job_id.like("pipe-%")))
        src = CompanySource(kind="greenhouse", key="acme-pipeline-test")
        s.add(src)
        s.flush()
        upsert_jobs(s, src, FetchResult(jobs=_jobs(10), complete=True))
        s.flush()

        def open_count() -> int:
            return s.scalar(
                select(func.count()).where(Job.source_id == src.id, Job.status == "open")
            )

        assert open_count() == 10
        for _ in range(3):  # an API change that returns an empty list, run after run
            st = upsert_jobs(s, src, FetchResult(jobs=[], complete=True))
            assert st.suspect and st.closed == 0
        assert open_count() == 10

        # A normal turnover still closes the role that disappeared, after two misses.
        for _ in range(2):
            st = upsert_jobs(s, src, FetchResult(jobs=_jobs(9), complete=True))
            assert not st.suspect
        assert open_count() == 9
        s.rollback()


def test_production_refuses_the_default_session_secret(monkeypatch):
    import pytest as _pytest
    from pydantic import ValidationError

    from app.config import Settings

    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("WEB_URL", "https://rolecall.example.com")
    monkeypatch.delenv("JWT_SECRET", raising=False)
    with _pytest.raises(ValidationError):
        Settings(_env_file=None)
    monkeypatch.setenv("JWT_SECRET", "x" * 48)
    assert Settings(_env_file=None).env == "production"


def test_hosted_postgres_urls_use_psycopg3():
    from app.config import Settings

    neon = "postgresql://u:p@ep-x.aws.neon.tech/neondb?sslmode=require"
    assert Settings(_env_file=None, database_url=neon).database_url.startswith(
        "postgresql+psycopg://u:p@ep-x"
    )
    assert Settings(_env_file=None, database_url="postgres://u:p@h/db").database_url == (
        "postgresql+psycopg://u:p@h/db"
    )


def test_duplicate_and_moved_postings_are_reused_not_reinserted(db_url):
    from app.db import session_scope
    from app.models import CompanySource, Job

    with session_scope() as s:
        s.execute(delete(Job).where(Job.source_job_id.like("pipe-%")))
        old = CompanySource(kind="greenhouse", key="acme-old-board")
        new = CompanySource(kind="greenhouse", key="acme-new-board")
        s.add_all([old, new])
        s.flush()
        upsert_jobs(s, old, FetchResult(jobs=_jobs(3), complete=True))
        s.flush()
        # The company moved boards, and one posting is listed twice in the same fetch.
        listing = _jobs(3) + _jobs(1)
        st = upsert_jobs(s, new, FetchResult(jobs=listing, complete=True))
        s.flush()
        rows = s.scalars(select(Job).where(Job.source_job_id.like("pipe-%"))).all()
        assert len(rows) == 3 and {r.source_id for r in rows} == {new.id}
        assert st.created == 0
        s.rollback()


def test_health_answers_head_for_uptime_monitors():
    from fastapi.testclient import TestClient

    from app.main import app

    c = TestClient(app)
    assert c.head("/api/health").status_code == 200
    assert c.get("/api/health").json() == {"ok": True}
