"""Local-only FastAPI surface for ST Research Copilot v8."""
from __future__ import annotations

import logging
import json
import sqlite3
from datetime import date
from collections.abc import Iterator
from pathlib import Path as FilePath
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Path, Query, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response,StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from api_contract import (
    API_CONTRACT_VERSION,
    ResearchRequest,
    RouteDecision,
    StockDossierPayload,
)
from api_contract_v2 import (
    API_CONTRACT_VERSION_V2,
    ResearchResponseV2,
    ResearchStreamEventV2,
)
from answer_engine import CONTRACT_VERSION as ANSWER_CONTRACT_VERSION
from dossier_service import DossierNotFoundError, build_stock_dossier
from evidence_gateway import (
    DraftValidationRequest,
    EvidencePack,
    ValidationReport,
    build_evidence_pack,
    validate_research_draft,
)
from experience_contract import (
    ExperienceCandidateInput,
    ExperienceFeedbackRequest,
    ExperienceRecord,
    ExperienceReviewRequest,
    ExperienceStatus,
)
from experience_auto_accept import auto_accept_candidate
from learning_status import build_learning_status
from market_risk import build_market_risk_status
from workbench_views import get_reading_view
from experience_distiller import distill_run_feedback
from experience_governance import (
    ExperienceGovernanceRepository,
    detect_experience_conflicts,
    export_accepted_registry,
    governance_status,
)
from experience_review import (
    ExperienceReviewDecisionExport,
    ExperienceReviewQueue,
    build_review_queue,
    validate_decision_export,
)
from llm_adapter import openai_configured
from answer_pipeline import answer, answer_deterministic
from orchestrator import route_only
from orchestrator_v2 import stream_events_v2
from research_repository import (
    EvidencePackAuditRecord,
    ExperienceRepository,
    ResearchRunCreate,
    ResearchRunLedger,
    ResearchRunRecord,
)
from p7_daily import DailyIntelligencePayload, build_daily_payload
from settings import (
    ACCEPTED_EXPERIENCE_REGISTRY_PATH,
    EXPERIENCE_GOVERNANCE_DB,
    EXPERIENCE_REPOSITORY_DB,
    RESEARCH_RUN_LEDGER_DB,
    MARKET_ACTIVITY_DB,
    MARKET_ACTIVITY_MANIFEST_PATH,
    P7_INTELLIGENCE_DB,
    FRESHNESS_MANIFEST_PATH,
)


logger = logging.getLogger(__name__)
experience_repository = ExperienceRepository(EXPERIENCE_REPOSITORY_DB)
research_run_ledger = ResearchRunLedger(RESEARCH_RUN_LEDGER_DB)
experience_governance_repository = ExperienceGovernanceRepository(EXPERIENCE_GOVERNANCE_DB)


def _accepted_registry_output() -> FilePath:
    if experience_repository.path == EXPERIENCE_REPOSITORY_DB:
        return ACCEPTED_EXPERIENCE_REGISTRY_PATH
    return experience_repository.path.parent / "accepted_experiences_v1.json"


class SPAStaticFiles(StaticFiles):
    """Serve index.html for client routes while preserving real 404s."""

    async def get_response(self, path: str, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            leaf = path.rsplit("/", 1)[-1]
            if (
                exc.status_code != 404
                or path.startswith("api/")
                or "." in leaf
            ):
                raise
            return await super().get_response("index.html", scope)


def orchestrate(request: ResearchRequest) -> ResearchResponseV2:
    """Patchable API boundary used by JSON and NDJSON endpoints."""
    return answer(request)


def orchestrate_deterministic(request: ResearchRequest) -> ResearchResponseV2:
    """Return the validated local answer without waiting for an LLM provider."""
    return answer_deterministic(request)

app = FastAPI(
    title="ST Research Copilot API",
    version="0.1.0",
    description="Local-only, evidence-grounded ST research API.",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


@app.get("/api/v1/health")
def health() -> dict[str, object]:
    return {
        "status": "ok",
        "api_contract_version": API_CONTRACT_VERSION_V2,
        "request_contract_version": API_CONTRACT_VERSION,
        "response_contract_version": API_CONTRACT_VERSION_V2,
        "answer_contract_version": ANSWER_CONTRACT_VERSION,
        "llm_available": openai_configured(),
        "database_mode": "read_only",
    }


@app.get("/api/v1/p7/daily", response_model=DailyIntelligencePayload)
def p7_daily_intelligence(
    as_of: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    top_n: int = Query(default=20, ge=1, le=100),
) -> DailyIntelligencePayload:
    day = as_of
    if day is None and MARKET_ACTIVITY_MANIFEST_PATH.is_file():
        try:
            day = str(json.loads(
                MARKET_ACTIVITY_MANIFEST_PATH.read_text(encoding="utf-8")
            ).get("checked_through") or "")
        except (OSError, json.JSONDecodeError):
            day = ""
    if not day:
        raise HTTPException(status_code=404, detail="P7 尚无可读取的活动日期")
    try:
        return build_daily_payload(
            as_of=day, activity_database=MARKET_ACTIVITY_DB,
            intelligence_database=P7_INTELLIGENCE_DB, top_n=top_n,
        )
    except (FileNotFoundError, ValueError, sqlite3.DatabaseError) as exc:
        logger.exception("P7 daily payload failed")
        raise HTTPException(status_code=500, detail="P7 每日研究页生成失败") from exc


@app.post("/api/v1/route", response_model=RouteDecision)
def route(request: ResearchRequest) -> RouteDecision:
    return route_only(request)


@app.post("/api/v1/answers", response_model=ResearchResponseV2)
def answers(request: ResearchRequest) -> ResearchResponseV2:
    try:
        return orchestrate(request)
    except (FileNotFoundError, ValueError) as exc:
        logger.exception("deterministic answer execution failed")
        raise HTTPException(
            status_code=500,
            detail={"code": "deterministic_execution_failed", "message": "研究内核执行失败。"},
        ) from exc


def _ndjson_stream(request: ResearchRequest) -> Iterator[str]:
    request_with_id = request
    if request.request_id is None:
        request_with_id = request.model_copy(update={"request_id": f"req-{uuid4().hex}"})
    try:
        deterministic = orchestrate_deterministic(request_with_id)
        deterministic_events = stream_events_v2(request_with_id, deterministic)
        sequence = 0

        def emit(event: ResearchStreamEventV2) -> str:
            nonlocal sequence
            sequence += 1
            return event.model_copy(update={"sequence": sequence}).model_dump_json() + "\n"

        if request_with_id.llm_mode == "off" or deterministic.answer_card is None:
            for event in deterministic_events:
                if event.event == "answer_card":
                    event = event.model_copy(update={"payload": {
                        "answer_card": deterministic.answer_card,
                        "response": deterministic.model_dump(mode="json"),
                    }})
                yield emit(event)
            return

        for event in deterministic_events:
            if event.event not in {"accepted", "interpreted", "routed", "answer_card"}:
                continue
            if event.event == "answer_card":
                event = event.model_copy(update={"payload": {
                    "answer_card": deterministic.answer_card,
                    "response": deterministic.model_dump(mode="json"),
                }})
            yield emit(event)

        try:
            enriched = orchestrate(request_with_id)
        except Exception:
            logger.exception("LLM enrichment failed after deterministic answer")
            enriched = deterministic.model_copy(update={
                "degraded": True,
                "degraded_reasons": [
                    *deterministic.degraded_reasons,
                    "LLM 分析叙述不可用，已保留确定性证据菜单。",
                ],
            })
        for event in stream_events_v2(request_with_id, enriched):
            if event.event in {"claim_block", "degraded", "completed"}:
                yield emit(event)
    except Exception:
        logger.exception("deterministic answer stream failed")
        event = ResearchStreamEventV2(
            request_id=request_with_id.request_id or "req-error",
            sequence=locals().get("sequence", 0) + 1,
            event="error",
            payload={"code": "stream_failed", "message": "研究内核执行失败。"},
        )
        yield event.model_dump_json() + "\n"


@app.post("/api/v1/answers/stream")
def answer_stream(request: ResearchRequest) -> StreamingResponse:
    return StreamingResponse(
        _ndjson_stream(request),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@app.get("/api/v1/stocks/{symbol}/dossier", response_model=StockDossierPayload)
def stock_dossier(
    symbol: str = Path(pattern=r"^[0-9]{6}$"),
    announcement_focus: str | None = Query(default=None, max_length=256),
) -> StockDossierPayload:
    try:
        return build_stock_dossier(symbol, announcement_focus=announcement_focus)
    except DossierNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": "dossier_not_found", "message": "当前快照没有该股票的个股材料。"},
        ) from exc
    except ValueError as exc:
        logger.exception("dossier data validation failed")
        raise HTTPException(
            status_code=500,
            detail={"code": "dossier_invalid", "message": "个股材料校验失败。"},
        ) from exc


@app.post("/api/v1/research/evidence", response_model=EvidencePack)
def research_evidence(request: ResearchRequest) -> EvidencePack:
    """Build a self-contained EvidencePack without network or research DB writes."""
    try:
        return build_evidence_pack(
            request.model_copy(update={"llm_mode": "off"}),
            experience_repository=experience_repository,
        )
    except (FileNotFoundError, ValueError) as exc:
        logger.exception("evidence gateway execution failed")
        raise HTTPException(
            status_code=500,
            detail={"code": "evidence_gateway_failed", "message": "只读证据网关执行失败。"},
        ) from exc


@app.post("/api/v1/research/validate", response_model=ValidationReport)
def research_validate(request: DraftValidationRequest) -> ValidationReport:
    return validate_research_draft(request.evidence_pack, request.draft)


@app.post(
    "/api/v1/research/runs",
    response_model=ResearchRunRecord,
    status_code=status.HTTP_201_CREATED,
)
def record_research_run(request: ResearchRunCreate) -> ResearchRunRecord:
    try:
        return research_run_ledger.record(request)
    except ValueError as exc:
        raise HTTPException(status_code=422,detail=str(exc)) from exc


@app.get("/api/v1/research/runs", response_model=list[ResearchRunRecord])
def list_research_runs(limit: int = Query(default=50, ge=1, le=200)) -> list[ResearchRunRecord]:
    """Immutable raw runs; corrected reading identity is a separate resource."""
    return research_run_ledger.list(limit=limit)


@app.get("/api/v1/research/identity-corrections")
def get_research_identity_corrections() -> dict[str, object]:
    from research_identity_notes import reading_view
    return reading_view(ledger_db=research_run_ledger.path)


@app.get("/api/v1/research/corrections")
def get_research_corrections() -> dict[str, object]:
    from research_corrections import reading_view
    return reading_view(ledger_db=research_run_ledger.path)


@app.get("/api/v1/research/runs/{run_id}", response_model=ResearchRunRecord)
def get_research_run(
    run_id: str = Path(pattern=r"^RUN-[A-F0-9]{24}$"),
) -> ResearchRunRecord:
    try:
        return research_run_ledger.get(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="research run 不存在") from exc


@app.get(
    "/api/v1/research/evidence/{pack_id}",
    response_model=EvidencePackAuditRecord,
)
def get_research_evidence_pack(
    pack_id: str = Path(pattern=r"^EP-[A-F0-9]{20}$"),
) -> EvidencePackAuditRecord:
    try:
        return research_run_ledger.get_evidence_pack(pack_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="EvidencePack 尚未持久化") from exc


@app.post("/api/v1/research/runs/{run_id}/feedback")
def add_research_feedback(
    request: ExperienceFeedbackRequest,
    run_id: str = Path(pattern=r"^RUN-[A-F0-9]{24}$"),
) -> dict[str, object]:
    try:
        feedback_id = research_run_ledger.add_feedback(
            run_id,
            category=request.category,
            feedback_text=request.feedback_text,
            submitted_by=request.submitted_by,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="research run 不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422,detail=str(exc)) from exc
    run = research_run_ledger.get(run_id)
    candidate_input = distill_run_feedback(run, request)
    candidate = None
    auto_acceptance = None
    if candidate_input is not None:
        candidate = experience_repository.propose(candidate_input)
        research_run_ledger.link_experience(run_id, candidate.experience_id, "candidate_source")
        auto_acceptance = auto_accept_candidate(
            candidate,
            repository=experience_repository,
            ledger=research_run_ledger,
            registry_output=_accepted_registry_output(),
        )
        candidate = experience_repository.get(candidate.experience_id)
    return {
        "feedback_id": feedback_id,
        "experience_candidate": candidate.model_dump(mode="json") if candidate else None,
        "auto_acceptance": (
            auto_acceptance.model_dump(mode="json") if auto_acceptance else None
        ),
    }


def _review_experience_record(
    experience_id: str,
    request: ExperienceReviewRequest,
) -> ExperienceRecord:
    current = experience_repository.get(experience_id)
    if request.action == "accept":
        active = experience_repository.list(status=ExperienceStatus.ACCEPTED, limit=1000)
        blocking = [
            conflict for conflict in detect_experience_conflicts([*active, current])
            if conflict.severity == "blocking" and experience_id in {
                conflict.left_experience_id, conflict.right_experience_id,
            }
        ]
        if blocking:
            raise ValueError(f"经验存在 blocking conflict: {blocking[0].detail}")
    updated = experience_repository.review(experience_id, request)
    if current.status == ExperienceStatus.ACCEPTED or updated.status == ExperienceStatus.ACCEPTED:
        export_accepted_registry(experience_repository, output=_accepted_registry_output())
    return updated


@app.get("/api/v1/experience-review/queue", response_model=ExperienceReviewQueue)
def get_experience_review_queue(
    limit: int = Query(default=10, ge=1, le=20),
) -> ExperienceReviewQueue:
    queue = build_review_queue(experience_repository, research_run_ledger, limit=limit)
    experience_repository.save_review_queue(queue.model_dump(mode="json"))
    return queue


@app.post("/api/v1/experience-review/decisions")
def apply_experience_review_decisions(
    request: ExperienceReviewDecisionExport,
) -> dict[str, object]:
    try:
        queue = ExperienceReviewQueue.model_validate(
            experience_repository.get_review_queue(request.review_session_id)
        )
        validate_decision_export(queue, request)
        applied: list[dict[str, object]] = []
        for decision in request.decisions:
            payload = decision.model_dump(mode="json")
            prior = experience_repository.get_review_decision(
                request.review_session_id, decision.card_id,
            )
            if prior is not None:
                if prior != payload:
                    raise ValueError("同一审阅卡已经提交过不同决定")
                applied.append({
                    "card_id": decision.card_id,
                    "status": experience_repository.get(decision.card_id).status.value,
                    "replayed": True,
                })
                continue
            status_value = ExperienceStatus.CANDIDATE.value
            if decision.decision != "defer":
                action = {
                    "accept_suggested": "accept",
                    "need_more_evidence": "block",
                    "reject": "ignore",
                }[decision.decision]
                updated = _review_experience_record(decision.card_id, ExperienceReviewRequest(
                    action=action,
                    actor_type="human",
                    reviewed_by="owner",
                    note=decision.note,
                ))
                status_value = updated.status.value
            experience_repository.record_review_decision(
                request.review_session_id, decision.card_id, payload,
            )
            applied.append({
                "card_id": decision.card_id,
                "status": status_value,
                "replayed": False,
            })
        return {"review_session_id": request.review_session_id, "applied": applied}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="审阅队列或经验不存在") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post(
    "/api/v1/experiences/candidates",
    response_model=ExperienceRecord,
    status_code=status.HTTP_201_CREATED,
)
def propose_experience(request: ExperienceCandidateInput) -> ExperienceRecord:
    """Codex and deterministic distillers may only create candidate records."""
    record = experience_repository.propose(request)
    auto_accept_candidate(
        record, repository=experience_repository, ledger=research_run_ledger,
        registry_output=_accepted_registry_output(),
    )
    return experience_repository.get(record.experience_id)


@app.get("/api/v1/experiences", response_model=list[ExperienceRecord])
def list_experiences(
    experience_status: ExperienceStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, ge=1, le=300),
) -> list[ExperienceRecord]:
    return experience_repository.list(status=experience_status, limit=limit)


@app.get("/api/v1/experience-governance/status")
def get_experience_governance_status() -> dict[str, object]:
    return governance_status(experience_repository, experience_governance_repository)


@app.get("/api/v1/learning/status")
def get_learning_status() -> dict[str, object]:
    return build_learning_status(
        experience_db=experience_repository.path, ledger_db=research_run_ledger.path,
        governance_db=experience_governance_repository.path,
        freshness_path=FRESHNESS_MANIFEST_PATH,
    )


@app.get("/api/v1/market-risk/status")
def get_market_risk_status() -> dict[str, object]:
    return build_market_risk_status()


@app.get('/api/v1/workbench/st-brief')
def get_st_brief(day: date | None = None) -> dict[str, object]:
    from st_brief import get_brief
    return get_brief(day.isoformat() if day else None)


@app.get('/api/v1/workbench/market')
def get_market_reading(refresh: bool = False) -> dict[str, object]:
    return get_reading_view('market', force=refresh)


@app.get('/api/v1/workbench/learning')
def get_learning_reading(refresh: bool = False) -> dict[str, object]:
    # A recorded Codex answer appears without repeating the deep market audit.
    result = get_reading_view('learning', force=refresh, experience_db=experience_repository.path, ledger_db=research_run_ledger.path)
    if result.get('availability') == 'available':
        from watch_price_window_notes import attach_price_window_notes
        from st_regime_comparison import load as load_regime
        attach_price_window_notes(result['data'], load_regime())
    return result


@app.get('/api/v1/workbench/swing')
def get_swing_reading() -> dict[str, object]:
    from trader_swing_reading import load
    data=load()
    return {'availability':data['availability'],'as_of':data.get('as_of'),'data':data,
            'refresh':{'in_progress':False,'last_error':None}}


@app.get('/api/v1/workbench/st-regime')
def get_st_regime_comparison() -> dict[str, object]:
    from st_regime_comparison import load
    data = load()
    return {'availability': data['availability'], 'as_of': data.get('through'), 'data': data,
            'refresh': {'in_progress': False, 'last_error': None}}


@app.get('/api/v1/workbench/history')
def get_history_inventory() -> dict[str, object]:
    from research_history import load
    data=load()
    return {'availability':data['availability'],'as_of':data.get('as_of'),'data':data,
            'refresh':{'in_progress':False,'last_error':None}}


@app.get('/api/v1/workbench/history/{symbol}')
def get_history_detail(symbol: str = Path(pattern=r'^(?:[036]\d{5}\.(?:SH|SZ)|\d{6}\.BJ|market)$')) -> dict[str, object]:
    from research_history import load
    data=load(symbol)
    return {'availability':data['availability'],'as_of':data.get('as_of'),'data':data,
            'refresh':{'in_progress':False,'last_error':None}}


@app.get('/api/v1/workbench/history-assets/{identity}')
def get_history_visual(identity: str = Path(pattern=r'^[a-f0-9]{64}$')) -> Response:
    from research_history import load_visual
    visual=load_visual(identity)
    if visual is None:raise HTTPException(status_code=404,detail='附件当前不可用')
    raw,mime=visual
    return Response(content=raw,media_type=mime,headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})


@app.get('/api/v1/workbench/history-files/{identity}')
def get_history_file(identity: str = Path(pattern=r'^[a-f0-9]{64}$')) -> Response:
    from research_history import load_file
    asset=load_file(identity)
    if asset is None:raise HTTPException(status_code=404,detail='附件当前不可用')
    raw,mime=asset
    return Response(content=raw,media_type=mime,headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})


@app.get("/api/v1/experiences/{experience_id}", response_model=ExperienceRecord)
def get_experience(
    experience_id: str = Path(pattern=r"^EXP-[A-F0-9]{20}$"),
) -> ExperienceRecord:
    try:
        return experience_repository.get(experience_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="experience 不存在") from exc


@app.post("/api/v1/experiences/{experience_id}/review", response_model=ExperienceRecord)
def review_experience(
    request: ExperienceReviewRequest,
    experience_id: str = Path(pattern=r"^EXP-[A-F0-9]{20}$"),
) -> ExperienceRecord:
    try:
        if request.actor_type == "owner_policy":
            raise PermissionError("owner_policy 只能由本地自动晋级器调用")
        return _review_experience_record(experience_id, request)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="experience 不存在") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


_WEB_DIST = FilePath(__file__).resolve().parent / "web/dist"
if _WEB_DIST.exists():
    app.mount("/", SPAStaticFiles(directory=_WEB_DIST, html=True), name="web")
