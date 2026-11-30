import importlib
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from src.api.deps import get_current_user
from src.api.main import app
from src.infrastructure.db.database import engine
from src.infrastructure.db.models import (
    Candidate,
    CandidateCVVersion,
    CandidateStatus,
    CostLog,
    HiringProcess,
    JobDescription,
    ProcessCandidate,
    ProcessStatus,
    User,
    UserRole,
    UserStatus,
)

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INTEGRATION_TESTS") != "1", reason="Requiere PostgreSQL local"
)


@pytest.fixture
def match_case(monkeypatch):
    worker = importlib.import_module("src.infrastructure.workers.tasks.run_match")
    reviewer = User(
        name="QA",
        last_name="Admin",
        email=f"{uuid.uuid4()}@example.test",
        role=UserRole.ADMIN,
        status=UserStatus.ACTIVE,
    )
    process = HiringProcess(
        name="QA Match",
        job_title="QA",
        area="QA",
        seniority="QA",
        recruiter=reviewer,
    )
    pending = ProcessCandidate(status=CandidateStatus.MATCH_PENDING)
    advanced = ProcessCandidate(
        status=CandidateStatus.PROFILING_COMPLETED,
        match_jd_version=1,
        match_percentage=91,
        match_explanation={"summary": "Anterior"},
    )
    with worker._SyncSession() as db:
        db.add(process)
        for row in (pending, advanced):
            candidate = Candidate(
                name="QA",
                last_name="CV",
                email=f"{uuid.uuid4()}@example.test",
                cv_file_url="synthetic.pdf",
            )
            row.candidate = candidate
            row.cv_version = CandidateCVVersion(
                candidate=candidate,
                original_file_url="synthetic.pdf",
                normalized_cv={"full_name": "QA"},
            )
            row.process = process
            db.add(row)
        db.flush()
        process_id, reviewer_id = process.id, reviewer.id
        pc_id, advanced_id = pending.id, advanced.id
        candidate_ids = [pending.candidate_id, advanced.candidate_id]
        db.commit()

    monkeypatch.setattr(worker, "_get_openai", lambda: None)
    monkeypatch.setattr(worker, "get_global_setting_dict_sync", lambda _db, _key, default: default)
    monkeypatch.setattr(worker, "get_active_ai_model_sync", lambda *_: "gpt-5.6-luna")
    monkeypatch.setattr(
        "src.application.ai.process_prompt_resolver.get_effective_prompt_sync",
        lambda *_: SimpleNamespace(system_prompt_text="QA"),
    )
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_user,
        lambda: SimpleNamespace(id=reviewer_id, role=UserRole.ADMIN),
    )
    jobs = []
    monkeypatch.setattr(
        worker.run_match,
        "delay",
        lambda *args: jobs.append(args) or SimpleNamespace(id=str(uuid.uuid4())),
    )
    try:
        with TestClient(app) as client:
            try:
                yield worker, client, process_id, pc_id, advanced_id, jobs
            finally:
                client.portal.call(engine.dispose)
    finally:
        with worker._SyncSession.begin() as db:
            db.execute(delete(CostLog).where(CostLog.process_id == process_id))
            db.execute(delete(HiringProcess).where(HiringProcess.id == process_id))
            db.execute(delete(Candidate).where(Candidate.id.in_(candidate_ids)))
            db.execute(delete(User).where(User.id == reviewer_id))


def test_rematch_reuses_cv_and_preserves_version_during_concurrent_edit(match_case, monkeypatch):
    worker, client, process_id, pc_id, advanced_id, jobs = match_case
    path = f"/api/v1/processes/{process_id}"
    entered = Event()
    edited = Event()
    evaluated = []

    def evaluate(**inputs):
        description = inputs["jd_text"]
        evaluated.append(description)
        if description == "Descripción 2":
            entered.set()
            assert edited.wait(10)
        return (
            {"overall_score": 84 if description == "Descripción 1" else 62},
            30,
            15,
            0,
            0,
            0,
            str(uuid.uuid4()),
        )

    monkeypatch.setattr(worker, "_call_openai_match", evaluate)

    assert (
        client.post(f"{path}/job-description", json={"jd_raw_text": "Descripción 1"}).status_code
        == 201
    )
    assert client.post(f"{path}/match").json()["queued"] == 1
    assert worker.run_match.apply(args=jobs.pop(), throw=True).result["overall_score"] == 84
    assert (
        client.post(f"{path}/job-description", json={"jd_raw_text": "Descripción 2"}).status_code
        == 201
    )
    review = client.get(f"{path}/candidates").json()
    assert review["match_review"] == {"jd_version": 2, "eligible": 1}
    assert {row["match_freshness"] for row in review["candidates"]} == {"OUTDATED"}
    assert (
        client.post(f"{path}/match", json={"mode": "rematch", "jd_version": 1}).status_code == 409
    )
    request = {"mode": "rematch", "jd_version": 2}
    assert client.post(f"{path}/match", json=request).json()["queued"] == 1
    assert client.post(f"{path}/match", json=request).json()["queued"] == 1

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(worker.run_match.apply, args=jobs.pop(), throw=True)
        try:
            assert entered.wait(10)
            previous = client.get(f"{path}/candidates").json()["candidates"]
            assert (
                next(row for row in previous if row["process_candidate_id"] == str(pc_id))[
                    "match_percentage"
                ]
                == 84
            )
            duplicate = pool.submit(worker.run_match.apply, args=jobs.pop(), throw=True)
            assert "skipped" in duplicate.result(timeout=10).result
            revision = client.post(f"{path}/job-description", json={"jd_raw_text": "Descripción 3"})
            assert revision.status_code == 201
        finally:
            edited.set()
        assert first.result(timeout=10).result["overall_score"] == 62

    assert evaluated == ["Descripción 1", "Descripción 2"]
    with worker._SyncSession() as db:
        row = db.get(ProcessCandidate, pc_id)
        advanced = db.get(ProcessCandidate, advanced_id)
        assert (row.match_jd_version, row.status, row.match_claim_id) == (2, "MATCHED", None)
        assert (advanced.match_jd_version, advanced.status, advanced.match_percentage) == (
            1,
            "PROFILING_COMPLETED",
            91,
        )
        assert (
            db.scalar(
                select(func.count()).select_from(CostLog).where(CostLog.process_id == process_id)
            )
            == 2
        )
    assert client.get(f"{path}/candidates").json()["match_review"] == {
        "jd_version": 3,
        "eligible": 1,
    }


def test_failed_rematch_restores_previous_result(match_case, monkeypatch):
    worker, client, process_id, pc_id, _advanced, jobs = match_case
    with worker._SyncSession.begin() as db:
        row = db.get(ProcessCandidate, pc_id)
        row.status = CandidateStatus.MATCHED
        row.match_jd_version = 1
        row.match_percentage = 88
        row.match_explanation = {"summary": "QA"}
        for version in (1, 2):
            db.add(
                JobDescription(
                    process_id=process_id,
                    version=version,
                    jd_raw_text=f"JD {version}",
                    structured_jd={},
                )
            )

    def fail(**_inputs):
        raise RuntimeError("Fallo controlado")

    monkeypatch.setattr(worker, "_call_openai_match", fail)
    path = f"/api/v1/processes/{process_id}"
    assert (
        client.post(f"{path}/match", json={"mode": "rematch", "jd_version": 2}).status_code == 200
    )
    result = worker.run_match.apply(args=jobs.pop(), throw=False)
    assert result.failed()
    with worker._SyncSession() as db:
        row = db.get(ProcessCandidate, pc_id)
        assert (row.status, row.match_jd_version, row.match_percentage, row.match_claim_id) == (
            "MATCHED",
            1,
            88,
            None,
        )
        process = db.get(HiringProcess, process_id)
        assert process.status != ProcessStatus.MATCH_PROCESSING
    assert client.get(f"{path}/candidates").json()["match_review"]["eligible"] == 1
