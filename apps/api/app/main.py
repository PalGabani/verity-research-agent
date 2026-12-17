from contextlib import asynccontextmanager
from typing import Annotated, cast

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from sqlalchemy import select, text
from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.db import engine, get_db
from app.models import Base, Claim, ResearchRun, Source
from app.research import _compose_report, research_graph
from app.schemas import (
    ClaimRead,
    ClaimUpdate,
    ResearchQuestion,
    RunDetail,
    RunSummary,
    SourceRead,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)
    yield


app = FastAPI(
    title="Verity Research API",
    description="A bounded research workflow with source-linked evidence.",
    version="0.1.0",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.frontend_origin, "http://127.0.0.1:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _source_read(source: Source) -> SourceRead:
    return SourceRead(
        id=source.id,
        title=source.title,
        url=source.url,
        domain=source.domain,
        excerpt=source.content[:300],
    )


def _claim_read(claim: Claim) -> ClaimRead:
    return ClaimRead(
        id=claim.id,
        text=claim.text,
        status=cast(str, claim.status),
        excerpt=claim.excerpt,
        source_id=claim.source_id,
        source_title=claim.source.title if claim.source else None,
        source_url=claim.source.url if claim.source else None,
    )


def _run_detail(run: ResearchRun) -> RunDetail:
    plan = run.plan_json or {}
    return RunDetail(
        id=run.id,
        question=run.question,
        status=cast(str, run.status),
        stage=run.stage,
        created_at=run.created_at,
        source_count=len(run.sources),
        claim_count=len(run.claims),
        objective=plan.get("objective"),
        subquestions=plan.get("subquestions", []),
        information_gaps=plan.get("information_gaps", []),
        sources=[_source_read(source) for source in run.sources],
        claims=[
            ClaimRead(
                id=claim.id,
                text=claim.text,
                status=cast(str, claim.status),
                excerpt=claim.excerpt,
                source_id=claim.source_id,
                source_title=claim.source.title if claim.source else None,
                source_url=claim.source.url if claim.source else None,
            )
            for claim in run.claims
        ],
        report_markdown=run.report_markdown,
        error=run.error,
    )


def _get_run_with_details(session: Session, run_id: int) -> ResearchRun | None:
    return session.scalar(
        select(ResearchRun)
        .where(ResearchRun.id == run_id)
        .options(
            selectinload(ResearchRun.sources),
            selectinload(ResearchRun.claims).selectinload(Claim.source),
        )
    )


@app.get("/health")
def health(db: Annotated[Session, Depends(get_db)]):
    db.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/research/runs", response_model=list[RunSummary])
def list_runs(
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    runs = db.scalars(
        select(ResearchRun)
        .options(selectinload(ResearchRun.sources), selectinload(ResearchRun.claims))
        .order_by(ResearchRun.created_at.desc())
        .offset(offset)
        .limit(limit)
    ).all()
    return [
        RunSummary(
            id=run.id,
            question=run.question,
            status=cast(str, run.status),
            created_at=run.created_at,
            source_count=len(run.sources),
            claim_count=len(run.claims),
        )
        for run in runs
    ]


@app.post("/research/runs", response_model=RunDetail, status_code=201)
def create_run(payload: ResearchQuestion, db: Annotated[Session, Depends(get_db)]):
    run = ResearchRun(question=payload.question.strip(), status="queued", stage="queued")
    db.add(run)
    db.commit()
    db.refresh(run)
    try:
        research_graph.invoke({"run_id": run.id, "question": run.question})
    except Exception as error:
        db.rollback()
        failed_run = db.get(ResearchRun, run.id)
        if failed_run is not None:
            failed_run.status = "failed"
            failed_run.stage = "failed"
            failed_run.error = str(error)[:2000]
            db.commit()
        raise HTTPException(status_code=502, detail=f"Research workflow failed: {error}") from error

    db.expire_all()
    completed_run = _get_run_with_details(db, run.id)
    if completed_run is None:
        raise HTTPException(status_code=500, detail="Research run disappeared after processing.")
    return _run_detail(completed_run)


@app.get("/research/runs/{run_id}", response_model=RunDetail)
def get_run(run_id: int, db: Annotated[Session, Depends(get_db)]):
    run = _get_run_with_details(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Research run not found.")
    return _run_detail(run)


@app.patch("/research/runs/{run_id}/claims/{claim_id}", response_model=ClaimRead)
def update_claim(
    run_id: int,
    claim_id: int,
    payload: ClaimUpdate,
    db: Annotated[Session, Depends(get_db)],
):
    run = _get_run_with_details(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Research run not found.")
    claim = next((claim for claim in run.claims if claim.id == claim_id), None)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found.")
    if payload.text is not None:
        claim.text = payload.text.strip()
    if payload.excerpt is not None:
        claim.excerpt = payload.excerpt.strip()
    if payload.status is not None:
        claim.status = payload.status
    db.add(claim)
    db.commit()
    db.refresh(claim)
    return _claim_read(claim)


@app.post("/research/runs/{run_id}/retry", response_model=RunDetail)
def retry_run(run_id: int, db: Annotated[Session, Depends(get_db)]):
    run = _get_run_with_details(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Research run not found.")
    run.sources.clear()
    run.claims.clear()
    run.plan_json = None
    run.report_markdown = None
    run.error = None
    run.status = "queued"
    run.stage = "queued"
    db.commit()

    try:
        research_graph.invoke({"run_id": run.id, "question": run.question})
    except Exception as error:
        db.rollback()
        failed_run = db.get(ResearchRun, run.id)
        if failed_run is not None:
            failed_run.status = "failed"
            failed_run.stage = "failed"
            failed_run.error = str(error)[:2000]
            db.commit()
        raise HTTPException(status_code=502, detail=f"Research workflow failed: {error}") from error

    db.expire_all()
    completed_run = _get_run_with_details(db, run_id)
    if completed_run is None:
        raise HTTPException(status_code=500, detail="Research run disappeared after processing.")
    return _run_detail(completed_run)


@app.get("/research/runs/{run_id}/export")
def export_run(run_id: int, db: Annotated[Session, Depends(get_db)]):
    run = _get_run_with_details(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Research run not found.")
    markdown = run.report_markdown or _compose_report(run)
    filename = f"verity-run-{run_id}.md"
    return PlainTextResponse(
        content=markdown,
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
