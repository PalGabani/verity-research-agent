import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main
import app.research as research
from app.db import get_db
from app.models import Base, Claim, ResearchRun

test_engine = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Base.metadata.create_all(bind=test_engine)
TestSession = sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)


def _noop_invoke(state: dict) -> dict:
    session = TestSession()
    try:
        run = session.get(ResearchRun, state["run_id"])
        if run is not None:
            run.status = "completed"
            run.stage = "completed"
            run.report_markdown = f"# Research report: {run.question}\n\nCompleted."
            session.commit()
    finally:
        session.close()
    return {}


@pytest.fixture
def db_session():
    session = TestSession()
    try:
        yield session
    finally:
        session.rollback()
        session.close()
        # Tests share one in-memory engine, so reset the schema to keep each
        # test isolated (committed rows survive a plain rollback).
        Base.metadata.drop_all(bind=test_engine)
        Base.metadata.create_all(bind=test_engine)


@pytest.fixture
def client(db_session, monkeypatch):
    monkeypatch.setattr(main, "engine", test_engine)
    monkeypatch.setattr(research, "SessionLocal", TestSession)

    def override_get_db():
        yield db_session

    main.app.dependency_overrides[get_db] = override_get_db
    with TestClient(main.app) as test_client:
        yield test_client
    main.app.dependency_overrides.clear()


def test_health_checks_database(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_missing_provider_fails_run_explicitly(client, monkeypatch):
    monkeypatch.setattr(research.settings, "openai_api_key", None)
    monkeypatch.setattr(research.settings, "tavily_api_key", None)
    response = client.post(
        "/research/runs",
        json={"question": "How does source verification improve research quality?"},
    )
    assert response.status_code == 502
    assert "OPENAI_API_KEY is required" in response.json()["detail"]

    runs = client.get("/research/runs")
    assert runs.status_code == 200
    assert runs.json()[0]["status"] == "failed"

    details = client.get(f"/research/runs/{runs.json()[0]['id']}")
    assert details.status_code == 200
    assert details.json()["stage"] == "failed"
    assert "OPENAI_API_KEY is required" in details.json()["error"]


def test_list_runs_supports_pagination(client, monkeypatch, db_session):
    monkeypatch.setattr(research.research_graph, "invoke", _noop_invoke)
    created = []
    for index in range(3):
        response = client.post(
            "/research/runs",
            json={"question": f"Pagination test question number {index} about sources."},
        )
        assert response.status_code == 201
        created.append(response.json()["id"])

    first_page = client.get("/research/runs?limit=2&offset=0")
    assert first_page.status_code == 200
    assert len(first_page.json()) == 2

    second_page = client.get("/research/runs?limit=2&offset=1")
    assert second_page.status_code == 200
    assert len(second_page.json()) == 2
    assert second_page.json()[0]["id"] != first_page.json()[0]["id"]

    last_page = client.get("/research/runs?limit=2&offset=2")
    assert last_page.status_code == 200
    assert len(last_page.json()) == 1
    assert last_page.json()[0]["id"] == created[0]


def test_update_claim_success(client, monkeypatch, db_session):
    monkeypatch.setattr(research.research_graph, "invoke", _noop_invoke)
    created = client.post(
        "/research/runs",
        json={"question": "What are the benefits of citing sources in research?"},
    )
    assert created.status_code == 201
    run_id = created.json()["id"]

    claim = Claim(
        run_id=run_id,
        text="Original claim text.",
        excerpt="original",
        status="unverified",
    )
    db_session.add(claim)
    db_session.commit()
    claim_id = claim.id

    response = client.patch(
        f"/research/runs/{run_id}/claims/{claim_id}",
        json={"text": "Updated claim text.", "status": "supported"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["text"] == "Updated claim text."
    assert body["status"] == "supported"
    assert body["excerpt"] == "original"

    missing_claim = client.patch(
        f"/research/runs/{run_id}/claims/{claim_id + 999}",
        json={"text": "x"},
    )
    assert missing_claim.status_code == 404

    missing_run = client.patch(
        "/research/runs/999999/claims/1",
        json={"text": "x"},
    )
    assert missing_run.status_code == 404


def test_export_run_returns_markdown(client, monkeypatch, db_session):
    monkeypatch.setattr(research.research_graph, "invoke", _noop_invoke)
    created = client.post(
        "/research/runs",
        json={"question": "Why do researchers keep source excerpts?"},
    )
    assert created.status_code == 201
    run_id = created.json()["id"]

    response = client.get(f"/research/runs/{run_id}/export")
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/markdown; charset=utf-8"
    assert f'filename="verity-run-{run_id}.md"' in response.headers["content-disposition"]
    body = response.text
    assert "# Research report:" in body
    assert "Why do researchers keep source excerpts?" in body

    missing = client.get("/research/runs/999999/export")
    assert missing.status_code == 404


def test_retry_run_resets_and_reruns(client, monkeypatch, db_session):
    monkeypatch.setattr(research.research_graph, "invoke", _noop_invoke)
    created = client.post(
        "/research/runs",
        json={"question": "Does retrying a failed research run work?"},
    )
    assert created.status_code == 201
    run_id = created.json()["id"]

    response = client.post(f"/research/runs/{run_id}/retry")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "completed"
    assert body["stage"] == "completed"
    assert body["error"] is None

    missing = client.post("/research/runs/999999/retry")
    assert missing.status_code == 404
