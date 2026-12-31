# zataone API routes

from __future__ import annotations
import asyncio
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    UploadFile,
)
from pydantic import BaseModel, Field

from zataone.api.auth import AuthContext, get_auth_context
from zataone.core.pipeline import CompliancePipeline, resolve_pipeline_mode
from zataone.services.billing_service import QuotaExceededError, record_check_usage
from zataone.services.rate_limit import client_ip, public_check_limiter
from zataone.policy_engine.jurisdiction.router import JurisdictionRouter as _JR
from zataone.core.verdict_display import enrich_api_verdict_payload
from zataone.models import (
    Asset as AssetModel,
    Evidence as EvidenceModel,
    Signal as SignalModel,
    Verdict as VerdictModel,
    Violation as ViolationModel,
)
from zataone.services.ingestion_service import IngestionService
from zataone.services.llm_final_review_service import (
    AssetNotReadyForLlmReview,
    BadLlmReviewOutput,
    merge_verdict_with_llm_review,
    run_llm_final_review,
)
from zataone.services.virality_review_service import (
    AssetNotReadyForViralityReview,
    run_virality_review,
)
from zataone.services.review_service import ReviewService, decision_to_dict
from zataone.storage.database import get_session_factory
from zataone.storage.object_store import ObjectStore

logger = logging.getLogger(__name__)

router = APIRouter()

_DOMAIN_RE = re.compile(r"^[a-z0-9_]+$")

# Pipeline singleton cache: one CompliancePipeline per domain, created once at first use.
# Avoids YAML + module loading + AST compilation on every request.
_pipeline_cache: dict[str, "CompliancePipeline"] = {}
_pipeline_cache_lock = threading.Lock()


def _get_pipeline(domain: str, jurisdiction: str = "US") -> "CompliancePipeline":
    j = _JR().normalize(jurisdiction)
    key = f"{domain}:{j}"
    if key not in _pipeline_cache:
        with _pipeline_cache_lock:
            if key not in _pipeline_cache:
                _pipeline_cache[key] = CompliancePipeline(domain=domain, jurisdiction=j)
    return _pipeline_cache[key]


def _resolve_domain(x_domain: str | None) -> str:
    """
    Resolve pipeline domain from optional X-Domain header.

    Env:
      ZATAONE_DEFAULT_DOMAIN — used when header is absent (default: ad_compliance).
      ZATAONE_ALLOWED_DOMAINS — comma-separated allowlist; if unset, only the default domain is allowed.
    The default domain is always permitted even if omitted from the explicit list.
    """
    default = (os.environ.get("ZATAONE_DEFAULT_DOMAIN") or "ad_compliance").strip() or "ad_compliance"
    default_l = default.lower()
    raw = (os.environ.get("ZATAONE_ALLOWED_DOMAINS") or "").strip()
    if raw:
        allowed = {p.strip().lower() for p in raw.split(",") if p.strip()}
    else:
        allowed = {default_l}
    allowed.add(default_l)

    req = (x_domain or "").strip().lower()
    if not req:
        req = default_l
    if not _DOMAIN_RE.match(req):
        raise HTTPException(status_code=400, detail="Invalid X-Domain")
    if req not in allowed:
        raise HTTPException(status_code=403, detail=f"Domain not allowed: {req}")
    return req


def _use_sync_pipeline() -> bool:
    """
    Run the compliance pipeline in the POST request (not BackgroundTasks).

    Cloud Run throttles CPU after the response unless configured otherwise, so
    background tasks often never finish. Cloud Run sets K_SERVICE; we default to
    sync there. Override with ZATAONE_ASYNC_PIPELINE=true or ZATAONE_SYNC_PIPELINE=false.
    """
    if os.environ.get("ZATAONE_ASYNC_PIPELINE", "").lower() in ("1", "true", "yes"):
        return False
    if os.environ.get("ZATAONE_SYNC_PIPELINE", "").lower() in ("0", "false", "no"):
        return False
    if os.environ.get("ZATAONE_SYNC_PIPELINE", "").lower() in ("1", "true", "yes"):
        return True
    return bool(os.environ.get("K_SERVICE"))


def _asset_common_fields(asset: Any) -> dict[str, Any]:
    """Lineage / review / media fields shared by status and list payloads."""
    return {
        "review_state": asset.review_state,
        "external_ref": asset.external_ref,
        "parent_asset_id": str(asset.parent_asset_id) if asset.parent_asset_id else None,
        "media_url": f"/assets/{asset.id}/media" if asset.storage_uri else None,
        "created_at": asset.created_at.isoformat() if asset.created_at else None,
    }


def _get_owned_asset(
    session: Any,
    asset_id: uuid.UUID,
    tenant_id: uuid.UUID | None,
) -> AssetModel | None:
    """Fetch asset by id, scoped to tenant_id when present (prevents cross-tenant access)."""
    q = session.query(AssetModel).filter(AssetModel.id == asset_id)
    if tenant_id is not None:
        q = q.filter(AssetModel.tenant_id == tenant_id)
    return q.first()


def _asset_status_dict(
    session: Any,
    asset_id: uuid.UUID,
    tenant_id: uuid.UUID | None = None,
) -> dict[str, Any] | None:
    """Build GET /assets/{id} payload, or None if asset missing or not owned by tenant."""
    asset = _get_owned_asset(session, asset_id, tenant_id)
    if asset is None:
        return None

    common = _asset_common_fields(asset)

    if asset.status == "processing":
        from zataone.core.pipeline_progress import get as pipeline_progress_get

        return {
            "status": "processing",
            "asset_id": str(asset_id),
            "pipeline_progress": pipeline_progress_get(str(asset_id)) or {},
            **common,
        }

    if asset.status == "failed":
        return {
            "status": "failed",
            "asset_id": str(asset_id),
            "detail": "Compliance pipeline did not complete; see Cloud Run logs.",
            **common,
        }

    verdict = (
        session.query(VerdictModel)
        .filter(VerdictModel.asset_id == asset_id)
        .order_by(VerdictModel.created_at.desc())
        .first()
    )
    if verdict is None:
        return {"status": asset.status, "asset_id": str(asset_id), **common}

    result = dict(verdict.result)
    verdict_formatted = _format_verdict_response(result)
    compliance_status = verdict_formatted.pop("status", "")
    meta = verdict_formatted.get("metadata") or {}
    out = {
        "status": "completed",
        "asset_id": str(asset_id),
        "compliance_status": compliance_status,
        **common,
        **verdict_formatted,
    }
    if result.get("llm_final_review"):
        out["llm_final_review"] = result["llm_final_review"]
    if meta.get("advisory_vlm"):
        out["advisory_vlm"] = meta["advisory_vlm"]
    if meta.get("pipeline_progress"):
        out["pipeline_progress"] = meta["pipeline_progress"]
    return out


def _store_media(data: bytes | None, content_type: str) -> str | None:
    """Persist original bytes; never block ingestion on storage failure."""
    if not data:
        return None
    try:
        return ObjectStore().put(data, content_type)
    except Exception:
        logger.exception("ObjectStore put failed; continuing without stored media")
        return None


# ---------------------------------------------------------------------------
# Request / Response schemas
# ---------------------------------------------------------------------------


class AssetCreateRequest(BaseModel):
    """Request body for POST /assets."""

    content: str = Field(..., description="Asset content (text or base64 for binary)")
    type: Literal["text", "image", "video", "audio"] = Field(
        ..., description="Asset type"
    )
    asset_id: str | None = Field(None, description="Optional asset identifier")
    metadata: dict[str, Any] | None = Field(None, description="Optional metadata")
    external_ref: str | None = Field(
        None, max_length=255, description="Client-side reference (campaign/creative id)"
    )
    parent_asset_id: str | None = Field(
        None, description="Asset id of the previous revision (resubmission chain)"
    )


class ReviewDecisionRequest(BaseModel):
    """Request body for POST /assets/{id}/review."""

    decision: Literal["approved", "rejected", "needs_changes"]
    reviewer: str | None = Field(None, max_length=255)
    reason: str | None = Field(None, max_length=4000)
    violation_feedback: list[dict[str, Any]] | None = Field(
        None,
        description=(
            "Per-violation labels: [{violation_id, rule_id, "
            "assessment: true_positive|false_positive, note}]"
        ),
    )
    source: Literal["human_review", "appeal", "platform_feedback"] = "human_review"


class InstantCheckRequest(BaseModel):
    """Request body for POST /check/instant (stateless, low-latency text check)."""

    text: str = Field(..., min_length=1, max_length=50000, description="Ad copy or page text to check")
    platform: str | None = Field(
        None,
        description="Ad platform scope: all | meta | google | tiktok | linkedin | amazon | x | snapchat | pinterest | reddit | microsoft",
    )
    vertical: str | None = Field(
        "all",
        description="Vertical focus: health_claims (Health, Wellness & Ad Claims — FTC/FDA) or all (all 11 categories)",
    )
    jurisdiction: str | None = Field("US", description="Jurisdiction code (US, EU, UK, CA, AU)")
    source_url: str | None = Field(None, max_length=2048, description="Optional page or ad manager URL")
    include_virality: bool = Field(False, description="Include offline Virality Index heuristic")


_VERTICAL_CATEGORIES: dict[str, set[str]] = {
    "health_claims": {"health", "misleading"},
    "health": {"health", "misleading"},
    "wellness": {"health", "misleading"},
}


_instant_engine: Any = None
_instant_engine_lock = threading.Lock()


def _get_instant_hybrid_engine():
    """Singleton HybridEngine for stateless /check/instant calls."""
    global _instant_engine
    if _instant_engine is None:
        with _instant_engine_lock:
            if _instant_engine is None:
                from zataone.policy_engine.hybrid import HybridEngine

                _instant_engine = HybridEngine()
    return _instant_engine


def _instant_check_auth(
    request: Request,
    authorization: str | None = Header(None, alias="Authorization"),
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-ID"),
) -> AuthContext:
    """
    Auth dependency for /check/instant.

    Follows standard Bearer / API-key auth by default. Set ZATAONE_PUBLIC_INSTANT_CHECK=1
    to allow public landing-page demo checks without credentials while keeping
    /assets and /review-queue protected.
    """
    if os.environ.get("ZATAONE_PUBLIC_INSTANT_CHECK", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        if not x_api_key and not authorization:
            public_check_limiter.check(client_ip(request))
            return AuthContext(tenant_id=None, api_key_id=None, authenticated=False)
    return get_auth_context(
        authorization=authorization, x_api_key=x_api_key, x_tenant_id=x_tenant_id
    )


@router.post("/check/instant")
def post_check_instant(
    body: InstantCheckRequest,
    auth: AuthContext = Depends(_instant_check_auth),
    x_platform: str | None = Header(None, alias="X-Platform"),
    x_jurisdiction: str | None = Header(None, alias="X-Jurisdiction"),
) -> dict[str, Any]:
    """
    Stateless, sub-20ms deterministic ad-copy compliance check.

    Built for the Gramtics Chrome extension and live landing-page checker:
    runs the deterministic HybridEngine pattern packs in memory without
    writing an asset row or invoking external LLMs. Use POST /assets for
    full multimodal inspection, persistence, and ReviewLens escalation.
    """
    from zataone.policy_engine.corpus.ontology_platform import (
        clause_matches_platform,
        normalize_platform,
    )
    from zataone.services.rewrite_service import suggest_compliant_rewrite
    from zataone.services.verdict_service import VerdictService

    t0 = time.perf_counter()
    platform = normalize_platform(body.platform or x_platform or "all")
    vertical = (body.vertical or "all").strip().lower()
    allowed_categories = _VERTICAL_CATEGORIES.get(vertical)
    jurisdiction = _JR().normalize(body.jurisdiction or x_jurisdiction or "US")
    text = body.text.strip()

    # Track monthly check usage for authenticated workspaces (best-effort if DB unavailable).
    usage: dict[str, Any] | None = None
    if auth.authenticated and auth.tenant_id is not None:
        session = None
        try:
            session = get_session_factory()()
            usage = record_check_usage(session, auth.tenant_id)
            session.commit()
        except QuotaExceededError as e:
            if session:
                session.rollback()
            raise HTTPException(status_code=402, detail=str(e)) from e
        except Exception:
            if session:
                session.rollback()
        finally:
            if session:
                session.close()

    engine = _get_instant_hybrid_engine()
    active_rule_ids: set[str] | None = None
    if platform != "all" or allowed_categories is not None:
        matched_rules: set[str] = set()
        for pack in engine._packs.values():
            if allowed_categories is not None and pack.category_id not in allowed_categories:
                continue
            cids = pack.clause_ids or []
            if platform == "all" or not cids or any(clause_matches_platform(str(c), platform) for c in cids):
                if pack.source_rule_ids:
                    matched_rules.update(str(r) for r in pack.source_rule_ids)
                else:
                    matched_rules.add(pack.primary_rule_id)
        active_rule_ids = matched_rules

    doc = SimpleNamespace(normalized_text=text, scene_descriptions=[], source_signal_ids=[])
    eval_result = engine.evaluate_full([], document=doc, active_rule_ids=active_rule_ids)

    raw_violations: list[dict[str, Any]] = []
    for v in eval_result.violations:
        ev = dict(v.evidence_data or {})
        pack = engine._packs.get(str(ev.get("canonical_id") or ""))
        cat_id = ev.get("category_id") or (pack.category_id if pack else None)
        if allowed_categories is not None and cat_id and cat_id not in allowed_categories:
            continue
        clause_ids = list(ev.get("clause_ids") or [])
        if platform != "all" and clause_ids:
            filtered_cids = [c for c in clause_ids if clause_matches_platform(str(c), platform)]
            if filtered_cids:
                clause_ids = filtered_cids
        raw_violations.append(
            {
                "rule_id": v.rule_id,
                "canonical_id": ev.get("canonical_id") or v.rule_id,
                "category_id": cat_id,
                "violation_type": v.violation_type,
                "severity": (pack.severity.upper() if pack else "HIGH"),
                "severity_score": float(v.severity or 0.7),
                "confidence": float(ev.get("confidence") or 0.7),
                "priority": int(ev.get("priority") or (pack.priority if pack else 60)),
                "matched_text": ev.get("source_text") or ev.get("matched_text"),
                "matched_term": ev.get("matched_term") or ev.get("matched_text"),
                "matcher": ev.get("matcher"),
                "span": ev.get("matched_span"),
                "clause_ids": clause_ids,
                "is_absolute": bool(pack.is_absolute) if pack else False,
                "qualifier_classes": list(pack.qualifier_classes) if pack else [],
                "evidence_data": ev,
            }
        )

    verdict_bundle = VerdictService().generate({"violations": raw_violations, "signals": []})
    status_str = verdict_bundle["status"]
    if not raw_violations and eval_result.semantic_review_recommended:
        status_str = "REVIEW_REQUIRED"

    rewrite = suggest_compliant_rewrite(text, raw_violations, platform=platform)
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    out: dict[str, Any] = {
        "mode": "instant",
        "status": "completed",
        "compliance_status": status_str,
        "verdict": verdict_bundle["verdict"],
        "risk_score": verdict_bundle["risk_score"],
        "platform": platform,
        "vertical": vertical if allowed_categories is not None else "all",
        "jurisdiction": jurisdiction,
        "packs_evaluated": eval_result.packs_evaluated,
        "latency_ms": latency_ms,
        "semantic_review_recommended": eval_result.semantic_review_recommended,
        "violations": raw_violations,
        "fix_suggestions": verdict_bundle["fix_suggestions"],
        "suggested_rewrite": rewrite,
    }
    if usage is not None:
        out["usage"] = usage
    if body.source_url:
        out["source_url"] = body.source_url
    if body.include_virality:
        from zataone.services.virality_review_service import score_virality_offline

        out["virality_index"] = score_virality_offline(text)
    return out


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def _metered_auth(auth: AuthContext = Depends(get_auth_context)) -> AuthContext:
    """Auth plus one unit of the workspace's monthly allowance, for routes that do paid work.

    Fails closed: if usage cannot be recorded, the work does not run.
    """
    if not auth.authenticated or auth.tenant_id is None:
        return auth
    session = get_session_factory()()
    try:
        record_check_usage(session, auth.tenant_id)
        session.commit()
    except QuotaExceededError as e:
        session.rollback()
        raise HTTPException(status_code=402, detail=str(e)) from e
    except Exception as e:
        session.rollback()
        logger.exception("could not record check usage")
        raise HTTPException(status_code=503, detail="Usage tracking is unavailable. Try again shortly.") from e
    finally:
        session.close()
    return auth


def _pipeline_mode_header(x_pipeline_mode: str | None) -> str | None:
    if x_pipeline_mode and x_pipeline_mode.strip().lower() in ("fast", "full"):
        return x_pipeline_mode.strip().lower()
    return None


def _merge_platform_metadata(
    metadata: dict[str, Any] | None,
    x_platform: str | None,
) -> dict[str, Any]:
    """Default platform=all; override via X-Platform or metadata.platform."""
    from zataone.policy_engine.corpus.ontology_platform import normalize_platform

    meta = dict(metadata or {})
    raw = meta.get("platform") or x_platform or "all"
    meta["platform"] = normalize_platform(str(raw))
    return meta


def _format_verdict_response(result: dict[str, Any]) -> dict[str, Any]:
    """Format pipeline verdict as API response."""
    formatted = {
        "verdict": result.get("verdict", ""),
        "risk_score": result.get("risk_score", 0.0),
        "status": result.get("status", ""),
        "violations": result.get("violations", []),
        "signals": result.get("signals", []),
        "fix_suggestions": result.get("fix_suggestions", []),
        "metadata": result.get("metadata", {}),
    }
    if result.get("virality_index") is not None:
        formatted["virality_index"] = result["virality_index"]
    return enrich_api_verdict_payload(formatted)


def _run_pipeline_background(
    asset: Any,
    asset_id: uuid.UUID,
    tenant_id: str | None,
    idempotency_key: str | None,
    domain: str,
    pipeline_mode: str | None = None,
    jurisdiction: str = "US",
) -> None:
    """Background task: run pipeline and persist result to existing asset."""
    import logging

    logger = logging.getLogger(__name__)
    try:
        pipeline = _get_pipeline(domain, jurisdiction)
        pipeline.run(
            asset,
            tenant_id=tenant_id,
            persist=True,
            idempotency_key=idempotency_key,
            existing_asset_id=asset_id,
            pipeline_mode=pipeline_mode,
        )
        logger.info("Background pipeline completed for asset %s", asset_id)
    except Exception as e:
        logger.exception("Background pipeline failed for asset %s: %s", asset_id, e)
        session = get_session_factory()()
        try:
            IngestionService().set_asset_status(session, asset_id, "failed")
        except Exception:
            logger.exception("Could not mark asset %s as failed", asset_id)
        finally:
            session.close()


@router.post("/assets")
def post_assets(
    background_tasks: BackgroundTasks,
    body: AssetCreateRequest,
    auth: AuthContext = Depends(_metered_auth),
    x_domain: str | None = Header(None, alias="X-Domain"),
    x_pipeline_mode: str | None = Header(None, alias="X-Pipeline-Mode"),
    x_jurisdiction: str | None = Header(None, alias="X-Jurisdiction"),
    x_platform: str | None = Header(None, alias="X-Platform"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    """
    Run compliance check on an asset (async).

    Returns immediately with status: processing and asset_id.
    Poll GET /assets/{asset_id} for the verdict when ready.

    Optional Idempotency-Key: if provided and an asset with the same key exists,
    returns the existing verdict without re-running the pipeline.
    """
    x_tenant_id = str(auth.tenant_id) if auth.tenant_id else None
    domain = _resolve_domain(x_domain)
    jurisdiction = _JR().normalize(x_jurisdiction)
    pm = _pipeline_mode_header(x_pipeline_mode)
    if idempotency_key:
        session = get_session_factory()()
        try:
            ingestion = IngestionService()
            existing = ingestion.find_existing_verdict(
                session, idempotency_key, tenant_id=x_tenant_id
            )
            if existing:
                eid, eresult = existing
                out = _format_verdict_response(eresult)
                out["asset_id"] = str(eid)
                return out
        finally:
            session.close()

    asset = SimpleNamespace(
        asset_id=body.asset_id,
        content=body.content,
        type=body.type,
        metadata=_merge_platform_metadata(body.metadata, x_platform),
    )

    storage_uri = _store_media(
        (body.content or "").encode("utf-8"), "text/plain; charset=utf-8"
    )

    asset_id = uuid.uuid4()
    session = get_session_factory()()
    try:
        ingestion = IngestionService()
        ingestion.create_asset_stub(
            session,
            asset,
            asset_id=asset_id,
            tenant_id=x_tenant_id,
            idempotency_key=idempotency_key,
            storage_uri=storage_uri,
            external_ref=body.external_ref,
            parent_asset_id=body.parent_asset_id,
            metadata=body.metadata,
        )
        session.commit()
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=str(e)) from e
    finally:
        session.close()

    if _use_sync_pipeline():
        try:
            _get_pipeline(domain, jurisdiction).run(
                asset,
                tenant_id=x_tenant_id,
                persist=True,
                idempotency_key=idempotency_key,
                existing_asset_id=asset_id,
                pipeline_mode=pm,
            )
        except Exception as e:
            session = get_session_factory()()
            try:
                IngestionService().set_asset_status(session, asset_id, "failed")
            finally:
                session.close()
            raise HTTPException(status_code=500, detail=str(e)) from e
        session = get_session_factory()()
        try:
            out = _asset_status_dict(session, asset_id)
            if out is None:
                raise HTTPException(status_code=404, detail="Asset not found")
            return out
        finally:
            session.close()

    background_tasks.add_task(
        _run_pipeline_background,
        asset,
        asset_id,
        x_tenant_id,
        idempotency_key,
        domain,
        pm,
        jurisdiction,
    )

    return {"status": "processing", "asset_id": str(asset_id), "pipeline_mode": resolve_pipeline_mode(pm), "jurisdiction": jurisdiction}


@router.post("/assets/image")
async def post_assets_image(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    external_ref: str | None = Form(None),
    parent_asset_id: str | None = Form(None),
    auth: AuthContext = Depends(_metered_auth),
    x_domain: str | None = Header(None, alias="X-Domain"),
    x_pipeline_mode: str | None = Header(None, alias="X-Pipeline-Mode"),
    x_jurisdiction: str | None = Header(None, alias="X-Jurisdiction"),
    x_platform: str | None = Header(None, alias="X-Platform"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    """
    Run compliance check on an uploaded image (async).

    Returns immediately with status: processing and asset_id.
    Poll GET /assets/{asset_id} for the verdict when ready.

    Optional Idempotency-Key: if provided and an asset with the same key exists,
    returns the existing verdict without re-running the pipeline.
    """
    x_tenant_id = str(auth.tenant_id) if auth.tenant_id else None
    domain = _resolve_domain(x_domain)
    jurisdiction = _JR().normalize(x_jurisdiction)
    pm = _pipeline_mode_header(x_pipeline_mode)
    if idempotency_key:
        session = get_session_factory()()
        try:
            ingestion = IngestionService()
            existing = ingestion.find_existing_verdict(
                session, idempotency_key, tenant_id=x_tenant_id
            )
            if existing:
                eid, eresult = existing
                out = _format_verdict_response(eresult)
                out["asset_id"] = str(eid)
                return out
        finally:
            session.close()

    try:
        image_bytes = await file.read()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to read file: {e}") from e

    asset = SimpleNamespace(
        asset_id=None,
        content=None,
        image_data=image_bytes,
        type="image",
        metadata=_merge_platform_metadata(None, x_platform),
    )

    storage_uri = _store_media(image_bytes, file.content_type or "image/png")

    asset_id = uuid.uuid4()
    session = get_session_factory()()
    try:
        ingestion = IngestionService()
        ingestion.create_asset_stub(
            session,
            asset,
            asset_id=asset_id,
            tenant_id=x_tenant_id,
            idempotency_key=idempotency_key,
            storage_uri=storage_uri,
            external_ref=external_ref,
            parent_asset_id=parent_asset_id,
        )
        session.commit()
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=str(e)) from e
    finally:
        session.close()

    if _use_sync_pipeline():

        def _run_img_pipeline() -> None:
            _get_pipeline(domain, jurisdiction).run(
                asset,
                tenant_id=x_tenant_id,
                persist=True,
                idempotency_key=idempotency_key,
                existing_asset_id=asset_id,
                pipeline_mode=pm,
            )

        try:
            await asyncio.to_thread(_run_img_pipeline)
        except Exception as e:
            session = get_session_factory()()
            try:
                IngestionService().set_asset_status(session, asset_id, "failed")
            finally:
                session.close()
            raise HTTPException(status_code=500, detail=str(e)) from e
        session = get_session_factory()()
        try:
            out = _asset_status_dict(session, asset_id)
            if out is None:
                raise HTTPException(status_code=404, detail="Asset not found")
            return out
        finally:
            session.close()

    background_tasks.add_task(
        _run_pipeline_background,
        asset,
        asset_id,
        x_tenant_id,
        idempotency_key,
        domain,
        pm,
        jurisdiction,
    )

    return {"status": "processing", "asset_id": str(asset_id), "pipeline_mode": resolve_pipeline_mode(pm), "jurisdiction": jurisdiction}


@router.post("/assets/document")
async def post_assets_document(
    file: UploadFile = File(...),
    per_page: bool = Form(False),
    auth: AuthContext = Depends(_metered_auth),
    x_domain: str | None = Header(None, alias="X-Domain"),
    x_pipeline_mode: str | None = Header(None, alias="X-Pipeline-Mode"),
    x_jurisdiction: str | None = Header(None, alias="X-Jurisdiction"),
) -> dict[str, Any]:
    """
    Run compliance check on an uploaded document (.txt/.pdf/.docx).

    Default (per_page=false): the whole document is scored as ONE text asset —
    a single overall verdict, same as pasting the text.
    per_page=true: one verdict per page plus a document rollup (worst page wins).

    Synchronous either way. Page count is capped (ZATAONE_DOC_MAX_PAGES,
    default 2 for now). File kind is sniffed from content, not the filename.
    Sentence-level detail lives in violation evidence spans.
    """
    from zataone.services.document_ingest_service import (
        DocumentParserUnavailableError,
        UnsupportedDocumentError,
        aggregate_page_verdicts,
        extract_pages,
        sniff_document_kind,
    )

    x_tenant_id = str(auth.tenant_id) if auth.tenant_id else None
    domain = _resolve_domain(x_domain)
    jurisdiction = _JR().normalize(x_jurisdiction)
    pm = _pipeline_mode_header(x_pipeline_mode)

    try:
        data = await file.read()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to read file: {e}") from e

    try:
        kind = sniff_document_kind(data, file.filename)
        pages = extract_pages(data, kind)
    except UnsupportedDocumentError as e:
        raise HTTPException(status_code=415, detail=str(e)) from e
    except DocumentParserUnavailableError as e:
        raise HTTPException(status_code=501, detail=str(e)) from e

    page_count = len(pages)

    if not per_page:
        # Single-score mode (default): whole document = one text asset,
        # exactly like the pasted-text approach.
        full_text = "\n\n".join(p for p in pages if p.strip()).strip()
        if not full_text:
            raise HTTPException(status_code=415, detail="No extractable text in document")

        asset = SimpleNamespace(
            asset_id=None,
            content=full_text,
            type="text",
            metadata={
                "source": "document_upload",
                "document_filename": file.filename,
                "document_kind": kind,
                "page_count": page_count,
                "per_page": False,
            },
        )
        asset_id = uuid.uuid4()
        session = get_session_factory()()
        try:
            IngestionService().create_asset_stub(
                session, asset, asset_id=asset_id, tenant_id=x_tenant_id
            )
            session.commit()
        except Exception as e:
            session.rollback()
            raise HTTPException(status_code=500, detail=str(e)) from e
        finally:
            session.close()

        def _run_doc_pipeline() -> dict[str, Any]:
            return _get_pipeline(domain, jurisdiction).run(
                asset,
                tenant_id=x_tenant_id,
                persist=True,
                existing_asset_id=asset_id,
                pipeline_mode=pm,
            )

        try:
            result = await asyncio.to_thread(_run_doc_pipeline)
        except Exception as e:
            session = get_session_factory()()
            try:
                IngestionService().set_asset_status(session, asset_id, "failed")
            finally:
                session.close()
            raise HTTPException(status_code=500, detail=str(e)) from e

        formatted = _format_verdict_response(result)
        return {
            "mode": "single",
            "asset_id": str(asset_id),
            "document": {
                "filename": file.filename,
                "kind": kind,
                "page_count": page_count,
                "status": formatted.get("status", ""),
                "risk_score": formatted.get("risk_score", 0.0),
            },
            **formatted,
            "pipeline_mode": resolve_pipeline_mode(pm),
            "jurisdiction": jurisdiction,
        }

    page_results: list[dict[str, Any]] = []

    for page_number, page_text in enumerate(pages, start=1):
        if not page_text.strip():
            page_results.append(
                {
                    "page_number": page_number,
                    "asset_id": None,
                    "status": "COMPLIANT",
                    "verdict": "no_extractable_text",
                    "risk_score": 0.0,
                    "violation_count": 0,
                    "violations": [],
                }
            )
            continue

        asset = SimpleNamespace(
            asset_id=None,
            content=page_text,
            type="text",
            metadata={
                "source": "document_upload",
                "document_filename": file.filename,
                "document_kind": kind,
                "page_number": page_number,
                "page_count": page_count,
            },
        )
        asset_id = uuid.uuid4()
        session = get_session_factory()()
        try:
            IngestionService().create_asset_stub(
                session, asset, asset_id=asset_id, tenant_id=x_tenant_id
            )
            session.commit()
        except Exception as e:
            session.rollback()
            raise HTTPException(status_code=500, detail=str(e)) from e
        finally:
            session.close()

        def _run_page_pipeline() -> dict[str, Any]:
            return _get_pipeline(domain, jurisdiction).run(
                asset,
                tenant_id=x_tenant_id,
                persist=True,
                existing_asset_id=asset_id,
                pipeline_mode=pm,
            )

        try:
            result = await asyncio.to_thread(_run_page_pipeline)
            formatted = _format_verdict_response(result)
            violations = formatted.get("violations") or []
            page_results.append(
                {
                    "page_number": page_number,
                    "asset_id": str(asset_id),
                    "status": formatted.get("status", ""),
                    "verdict": formatted.get("verdict", ""),
                    "risk_score": formatted.get("risk_score", 0.0),
                    "violation_count": len(violations),
                    "violations": violations,
                }
            )
        except Exception as e:
            session = get_session_factory()()
            try:
                IngestionService().set_asset_status(session, asset_id, "failed")
            finally:
                session.close()
            page_results.append(
                {
                    "page_number": page_number,
                    "asset_id": str(asset_id),
                    "status": "REVIEW_REQUIRED",
                    "verdict": "page_processing_failed",
                    "risk_score": 0.0,
                    "violation_count": 0,
                    "violations": [],
                    "error": str(e)[:500],
                }
            )

    rollup = aggregate_page_verdicts(page_results)
    return {
        "mode": "per_page",
        "document": {
            "filename": file.filename,
            "kind": kind,
            **rollup,
        },
        "pages": page_results,
        "pipeline_mode": resolve_pipeline_mode(pm),
        "jurisdiction": jurisdiction,
    }


@router.post("/assets/audio")
async def post_assets_audio(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    external_ref: str | None = Form(None),
    parent_asset_id: str | None = Form(None),
    auth: AuthContext = Depends(_metered_auth),
    x_domain: str | None = Header(None, alias="X-Domain"),
    x_pipeline_mode: str | None = Header(None, alias="X-Pipeline-Mode"),
    x_jurisdiction: str | None = Header(None, alias="X-Jurisdiction"),
    x_platform: str | None = Header(None, alias="X-Platform"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    """
    Run compliance check on uploaded audio: transcribe with Whisper (faster-whisper), then policy on text.

    Poll GET /assets/{asset_id} for the verdict when async; sync on Cloud Run (see _use_sync_pipeline).
    """
    x_tenant_id = str(auth.tenant_id) if auth.tenant_id else None
    domain = _resolve_domain(x_domain)
    jurisdiction = _JR().normalize(x_jurisdiction)
    pm = _pipeline_mode_header(x_pipeline_mode)
    if idempotency_key:
        session = get_session_factory()()
        try:
            ingestion = IngestionService()
            existing = ingestion.find_existing_verdict(
                session, idempotency_key, tenant_id=x_tenant_id
            )
            if existing:
                eid, eresult = existing
                out = _format_verdict_response(eresult)
                out["asset_id"] = str(eid)
                return out
        finally:
            session.close()

    try:
        audio_bytes = await file.read()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to read file: {e}") from e

    asset = SimpleNamespace(
        asset_id=None,
        content=None,
        audio_data=audio_bytes,
        audio_filename=file.filename or "audio.wav",
        type="audio",
        metadata=_merge_platform_metadata(None, x_platform),
    )

    storage_uri = _store_media(audio_bytes, file.content_type or "audio/wav")

    asset_id = uuid.uuid4()
    session = get_session_factory()()
    try:
        ingestion = IngestionService()
        ingestion.create_asset_stub(
            session,
            asset,
            asset_id=asset_id,
            tenant_id=x_tenant_id,
            idempotency_key=idempotency_key,
            storage_uri=storage_uri,
            external_ref=external_ref,
            parent_asset_id=parent_asset_id,
        )
        session.commit()
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=str(e)) from e
    finally:
        session.close()

    if _use_sync_pipeline():

        def _run_audio_pipeline() -> None:
            _get_pipeline(domain, jurisdiction).run(
                asset,
                tenant_id=x_tenant_id,
                persist=True,
                idempotency_key=idempotency_key,
                existing_asset_id=asset_id,
                pipeline_mode=pm,
            )

        try:
            await asyncio.to_thread(_run_audio_pipeline)
        except Exception as e:
            session = get_session_factory()()
            try:
                IngestionService().set_asset_status(session, asset_id, "failed")
            finally:
                session.close()
            raise HTTPException(status_code=500, detail=str(e)) from e
        session = get_session_factory()()
        try:
            out = _asset_status_dict(session, asset_id)
            if out is None:
                raise HTTPException(status_code=404, detail="Asset not found")
            return out
        finally:
            session.close()

    background_tasks.add_task(
        _run_pipeline_background,
        asset,
        asset_id,
        x_tenant_id,
        idempotency_key,
        domain,
        pm,
        jurisdiction,
    )

    return {"status": "processing", "asset_id": str(asset_id), "pipeline_mode": resolve_pipeline_mode(pm), "jurisdiction": jurisdiction}


@router.get("/assets/{asset_id}")
def get_asset(
    asset_id: uuid.UUID = Path(..., description="Asset ID from POST response"),
    auth: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """
    Get asset status and verdict.

    Returns status: processing while the compliance check runs, or status: completed
    with verdict, risk_score, violations, etc. when done.
    """
    session = get_session_factory()()
    try:
        out = _asset_status_dict(session, asset_id, tenant_id=auth.tenant_id)
        if out is None:
            raise HTTPException(status_code=404, detail="Asset not found")
        return out
    finally:
        session.close()


@router.get("/assets/{asset_id}/media")
def get_asset_media(
    asset_id: uuid.UUID = Path(..., description="Asset ID"),
    auth: AuthContext = Depends(get_auth_context),
) -> Response:
    """Serve the original uploaded media (image/audio/text) for review UIs."""
    session = get_session_factory()()
    try:
        asset = _get_owned_asset(session, asset_id, auth.tenant_id)
        if asset is None:
            raise HTTPException(status_code=404, detail="Asset not found")
        if not asset.storage_uri:
            raise HTTPException(status_code=404, detail="No media stored for this asset")
        storage_uri = asset.storage_uri
    finally:
        session.close()

    try:
        data, content_type = ObjectStore().get(storage_uri)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail="Stored media missing") from e
    return Response(content=data, media_type=content_type)


def _verdict_summary_rows(session: Any, asset_ids: list[uuid.UUID]) -> dict[uuid.UUID, dict]:
    """Latest verdict result per asset (ascending scan, last write wins)."""
    if not asset_ids:
        return {}
    rows = (
        session.query(VerdictModel)
        .filter(VerdictModel.asset_id.in_(asset_ids))
        .order_by(VerdictModel.created_at.asc())
        .all()
    )
    out: dict[uuid.UUID, dict] = {}
    for v in rows:
        out[v.asset_id] = dict(v.result) if v.result else {}
    return out


@router.get("/assets")
def list_assets(
    auth: AuthContext = Depends(get_auth_context),
    status: str | None = Query(None, description="processing | completed | failed"),
    review_state: str | None = Query(
        None,
        description="pending_review | final_approved | final_rejected | final_needs_changes | none",
    ),
    compliance_status: str | None = Query(
        None, description="COMPLIANT | REVIEW_REQUIRED | NON_COMPLIANT | LIKELY_REJECTED"
    ),
    rule_id: str | None = Query(None, description="Only assets where this rule fired"),
    external_ref: str | None = Query(None),
    parent_asset_id: uuid.UUID | None = Query(None),
    created_from: datetime | None = Query(None),
    created_to: datetime | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """List/filter assets with latest-verdict summaries (queue + dataset pulls)."""
    session = get_session_factory()()
    try:
        q = session.query(AssetModel)
        if auth.tenant_id is not None:
            q = q.filter(AssetModel.tenant_id == auth.tenant_id)
        if status:
            q = q.filter(AssetModel.status == status.strip().lower())
        if review_state:
            rs = review_state.strip().lower()
            if rs == "none":
                q = q.filter(AssetModel.review_state.is_(None))
            else:
                q = q.filter(AssetModel.review_state == rs)
        if external_ref:
            q = q.filter(AssetModel.external_ref == external_ref)
        if parent_asset_id:
            q = q.filter(AssetModel.parent_asset_id == parent_asset_id)
        if created_from:
            q = q.filter(AssetModel.created_at >= created_from)
        if created_to:
            q = q.filter(AssetModel.created_at <= created_to)
        if compliance_status:
            q = q.filter(
                session.query(VerdictModel.id)
                .filter(
                    VerdictModel.asset_id == AssetModel.id,
                    VerdictModel.status == compliance_status.strip().upper(),
                )
                .exists()
            )
        if rule_id:
            q = q.filter(
                session.query(ViolationModel.id)
                .filter(
                    ViolationModel.asset_id == AssetModel.id,
                    ViolationModel.rule_id == rule_id.strip(),
                )
                .exists()
            )

        total = q.count()
        assets = (
            q.order_by(AssetModel.created_at.desc()).offset(offset).limit(limit).all()
        )
        verdicts = _verdict_summary_rows(session, [a.id for a in assets])

        items = []
        for a in assets:
            result = verdicts.get(a.id) or {}
            items.append(
                {
                    "asset_id": str(a.id),
                    "type": a.type,
                    "status": a.status,
                    **_asset_common_fields(a),
                    "verdict": result.get("verdict"),
                    "compliance_status": result.get("status"),
                    "risk_score": result.get("risk_score"),
                    "rule_ids": sorted(
                        {
                            str(vi.get("rule_id"))
                            for vi in (result.get("violations") or [])
                            if isinstance(vi, dict) and vi.get("rule_id")
                        }
                    ),
                }
            )
        return {"items": items, "total": total, "limit": limit, "offset": offset}
    finally:
        session.close()


@router.get("/review-queue")
def get_review_queue(
    auth: AuthContext = Depends(get_auth_context),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """Assets awaiting human review, oldest first."""
    session = get_session_factory()()
    try:
        items = ReviewService().queue(
            session,
            tenant_id=auth.tenant_id,
            limit=limit,
            offset=offset,
        )
        return {"items": items, "count": len(items)}
    finally:
        session.close()


@router.post("/assets/{asset_id}/review", status_code=201)
def post_asset_review(
    body: ReviewDecisionRequest,
    asset_id: uuid.UUID = Path(..., description="Asset ID"),
    auth: AuthContext = Depends(get_auth_context),
    x_reviewer: str | None = Header(None, alias="X-Reviewer"),
) -> dict[str, Any]:
    """
    Record a human review decision; becomes the authoritative final state.

    Reviewer identity comes from the body, the X-Reviewer header, or the API key id.
    """
    reviewer = (body.reviewer or x_reviewer or "").strip()
    if not reviewer and auth.api_key_id:
        reviewer = f"api-key:{auth.api_key_id}"
    if not reviewer:
        raise HTTPException(
            status_code=400, detail="Provide reviewer in body or X-Reviewer header"
        )

    session = get_session_factory()()
    try:
        try:
            record = ReviewService().submit_decision(
                session,
                asset_id,
                reviewer=reviewer,
                decision=body.decision,
                reason=body.reason,
                violation_feedback=body.violation_feedback,
                source=body.source,
                tenant_id=auth.tenant_id,
            )
        except LookupError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        session.commit()
        out = decision_to_dict(record)
        review_state = (
            session.query(AssetModel.review_state)
            .filter(AssetModel.id == asset_id)
            .scalar()
        )
        out["review_state"] = review_state
    except HTTPException:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=str(e)) from e
    finally:
        session.close()

    try:
        from zataone.services.webhook_service import WebhookService

        WebhookService().fire_event_async(
            "review.completed",
            {
                "asset_id": str(asset_id),
                "decision": out["decision"],
                "review_state": out["review_state"],
                "reviewer": out["reviewer"],
            },
            tenant_id=auth.tenant_id,
        )
    except Exception:
        logger.exception("review.completed webhook dispatch failed")

    return out


@router.get("/assets/{asset_id}/reviews")
def get_asset_reviews(
    asset_id: uuid.UUID = Path(..., description="Asset ID"),
    auth: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """All recorded review decisions for an asset (audit/history view)."""
    session = get_session_factory()()
    try:
        if auth.tenant_id is not None:
            asset = _get_owned_asset(session, asset_id, auth.tenant_id)
            if asset is None:
                raise HTTPException(status_code=404, detail="Asset not found")
        items = ReviewService().decisions_for_asset(session, asset_id)
        return {"items": items, "count": len(items)}
    finally:
        session.close()


def _model_to_dict(obj: Any, exclude: set[str] | None = None) -> dict[str, Any]:
    """Convert SQLAlchemy model to JSON-serializable dict."""
    if obj is None:
        return {}
    from sqlalchemy import inspect as sa_inspect

    exclude = exclude or set()
    d: dict[str, Any] = {}
    # Iterate mapper column_attrs so Asset.meta (DB column "metadata") is
    # read via the Python attr. getattr(obj, "metadata") returns Base.metadata
    # (sqlalchemy MetaData) and breaks FastAPI JSON serialization.
    for attr in sa_inspect(obj).mapper.column_attrs:
        col = attr.columns[0]
        if col.name in exclude or attr.key in exclude:
            continue
        val = getattr(obj, attr.key)
        if hasattr(val, "hex"):
            d[col.name] = str(val)
        elif hasattr(val, "isoformat"):
            d[col.name] = val.isoformat()
        else:
            d[col.name] = val
    return d


@router.post("/assets/{asset_id}/llm-final-review")
async def post_llm_final_review(
    asset_id: uuid.UUID = Path(..., description="Asset with completed compliance verdict"),
    file: UploadFile | None = File(None),
    auth: AuthContext = Depends(_metered_auth),
    x_domain: str | None = Header(None, alias="X-Domain"),
) -> dict[str, Any]:
    """
    Optional advisory pass: load deterministic signals + verdict from DB, optionally VLM
    summary of an **uploaded** image, then one Gemini call. Does not replace the policy verdict.
    Re-upload the same image in `file` for best VLM+signals alignment (blobs are not stored on the asset).
    """
    domain = _resolve_domain(x_domain)
    image_bytes: bytes | None = None
    if file and file.filename:
        try:
            image_bytes = await file.read()
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Failed to read file: {e}") from e

    session = get_session_factory()()
    try:
        if auth.tenant_id is not None and _get_owned_asset(session, asset_id, auth.tenant_id) is None:
            raise HTTPException(status_code=404, detail="Asset not found")
        try:
            stored, vlm_status = run_llm_final_review(
                session, asset_id, domain=domain, image_bytes=image_bytes
            )
        except AssetNotReadyForLlmReview as e:
            msg = str(e)
            code = 404 if "not found" in msg.lower() else 400
            raise HTTPException(status_code=code, detail=msg) from e
        except BadLlmReviewOutput as e:
            raise HTTPException(status_code=502, detail=str(e)) from e
        except RuntimeError as e:
            raise HTTPException(status_code=503, detail=str(e)) from e

        merge_verdict_with_llm_review(session, asset_id, stored)
        session.commit()
        v = (
            session.query(VerdictModel)
            .filter(VerdictModel.asset_id == asset_id)
            .order_by(VerdictModel.created_at.desc())
            .first()
        )
        return {
            "llm_final_review": stored,
            "verdict": dict(v.result) if v and v.result else {},
            "advisory_vlm": vlm_status,
        }
    except HTTPException:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=str(e)) from e
    finally:
        session.close()


@router.post("/assets/{asset_id}/virality-review")
async def post_virality_review(
    asset_id: uuid.UUID = Path(..., description="Asset with ad copy (text, or extracted document text)"),
    auth: AuthContext = Depends(_metered_auth),
) -> dict[str, Any]:
    """
    Virality Index pass (advisory). Separate from compliance; does not change the policy verdict.

    The pipeline already scores text assets concurrently, so this is for re-scoring, for
    image/PDF assets, and for picking up a score that missed the pipeline's join deadline.
    """
    session = get_session_factory()()
    try:
        if auth.tenant_id is not None and _get_owned_asset(session, asset_id, auth.tenant_id) is None:
            raise HTTPException(status_code=404, detail="Asset not found")
        try:
            stored = run_virality_review(session, asset_id)
        except AssetNotReadyForViralityReview as e:
            msg = str(e)
            code = 404 if "not found" in msg.lower() else 400
            raise HTTPException(status_code=code, detail=msg) from e

        session.commit()
        v = (
            session.query(VerdictModel)
            .filter(VerdictModel.asset_id == asset_id)
            .order_by(VerdictModel.created_at.desc())
            .first()
        )
        return {
            "virality_index": stored,
            "verdict": dict(v.result) if v and v.result else {},
        }
    except HTTPException:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=str(e)) from e
    finally:
        session.close()


@router.get("/assets/{asset_id}/graph")
def get_asset_graph(
    asset_id: uuid.UUID = Path(..., description="Asset ID"),
    auth: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """
    Get full evidence graph for an asset.

    Returns asset, signals, violations, evidence, verdict.
    """
    session = get_session_factory()()
    try:
        asset = _get_owned_asset(session, asset_id, auth.tenant_id)
        if asset is None:
            raise HTTPException(status_code=404, detail="Asset not found")

        signals = session.query(SignalModel).filter(SignalModel.asset_id == asset_id).all()
        violations = (
            session.query(ViolationModel).filter(ViolationModel.asset_id == asset_id).all()
        )
        evidence = session.query(EvidenceModel).filter(EvidenceModel.asset_id == asset_id).all()
        verdict = (
            session.query(VerdictModel)
            .filter(VerdictModel.asset_id == asset_id)
            .order_by(VerdictModel.created_at.desc())
            .first()
        )

        verdict_dict = _model_to_dict(verdict) if verdict else {}
        verdict_result = verdict_dict.get("result") or {}
        meta = verdict_result.get("metadata") or {} if isinstance(verdict_result, dict) else {}
        document = meta.get("document")
        document_centric = meta.get("document_centric_enabled")
        policy_pack = meta.get("policy_pack")
        retrieval = meta.get("retrieval")

        return {
            "asset": _model_to_dict(asset),
            "document": document,
            "document_centric_enabled": document_centric,
            "policy_pack": policy_pack,
            "retrieval": retrieval,
            "signals": [_model_to_dict(s) for s in signals],
            "violations": [_model_to_dict(v) for v in violations],
            "evidence": [_model_to_dict(e) for e in evidence],
            "verdict": verdict_dict,
        }
    finally:
        session.close()


@router.get("/assets/{asset_id}/certificate")
def get_asset_certificate(
    asset_id: uuid.UUID = Path(..., description="Asset ID"),
    format: Literal["json", "html"] = Query("json", description="json or printable html"),
    auth: AuthContext = Depends(get_auth_context),
):
    """
    Export a tamper-evident Gramtics Compliance Certificate for an asset.

    Includes asset hash, deterministic findings, clause citations, and any
    authoritative human review decision recorded in ReviewLens.
    """
    import hashlib
    from html import escape as html_esc

    session = get_session_factory()()
    try:
        asset = _get_owned_asset(session, asset_id, auth.tenant_id)
        if asset is None:
            raise HTTPException(status_code=404, detail="Asset not found")

        verdict = (
            session.query(VerdictModel)
            .filter(VerdictModel.asset_id == asset_id)
            .order_by(VerdictModel.created_at.desc())
            .first()
        )
        violations = (
            session.query(ViolationModel).filter(ViolationModel.asset_id == asset_id).all()
        )
        decisions = ReviewService().decisions_for_asset(session, asset_id)
        latest_decision = decisions[0] if decisions else None
        verdict_res = dict(verdict.result) if verdict and verdict.result else {}
        meta = verdict_res.get("metadata") or {}

        payload = {
            "certificate_version": "1.0",
            "issuer": "Gramtics (ZataOne Compliance Engine)",
            "issued_at": datetime.utcnow().isoformat() + "Z",
            "asset_id": str(asset.id),
            "asset_type": asset.type,
            "content_hash": asset.content_hash,
            "external_ref": asset.external_ref,
            "created_at": asset.created_at.isoformat() if asset.created_at else None,
            "review_state": asset.review_state,
            "compliance_status": verdict_res.get("status") or asset.status,
            "verdict": verdict_res.get("verdict"),
            "risk_score": verdict_res.get("risk_score"),
            "policy_pack": meta.get("policy_pack"),
            "violations": [
                {
                    "rule_id": v.rule_id,
                    "severity": v.severity,
                    "clause_ids": (v.evidence_data or {}).get("clause_ids", []),
                    "matched_term": (v.evidence_data or {}).get("matched_term")
                    or (v.evidence_data or {}).get("matched_text"),
                }
                for v in violations
            ],
            "human_review": latest_decision,
            "all_review_decisions": decisions,
        }
        canonical_json = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        cert_hash = hashlib.sha256(canonical_json).hexdigest()
        payload["verification_sha256"] = cert_hash
        payload["certificate_id"] = f"GRM-{str(asset.id)[:8].upper()}-{cert_hash[:8].upper()}"

        if format == "json":
            return payload

        status_label = (
            (latest_decision.get("decision") or "").upper()
            if latest_decision
            else str(payload["compliance_status"] or "PENDING").upper()
        )
        v_rows = "".join(
            f"<tr><td>{html_esc(str(v['rule_id']))}</td>"
            f"<td>{html_esc(str(v['severity']))}</td>"
            f"<td>{html_esc(', '.join(v['clause_ids']) or '—')}</td>"
            f"<td>{html_esc(str(v['matched_term'] or '—'))}</td></tr>"
            for v in payload["violations"]
        ) or "<tr><td colspan='4'>No policy violations recorded.</td></tr>"

        rev_html = (
            f"<p><strong>Decision:</strong> {html_esc(str(latest_decision['decision']).upper())} "
            f"by {html_esc(str(latest_decision['reviewer']))} "
            f"on {html_esc(str(latest_decision.get('created_at', ''))[:19])}</p>"
            f"<p><strong>Notes:</strong> {html_esc(str(latest_decision.get('reason') or '—'))}</p>"
            if latest_decision
            else "<p>No human sign-off recorded yet (automated engine verdict only).</p>"
        )

        html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"/>
<title>Gramtics Compliance Certificate — {html_esc(payload['certificate_id'])}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Inter,sans-serif;max-width:820px;margin:32px auto;padding:0 20px;color:#10201c;line-height:1.55}}
.cert{{border:2px solid #0f6b5b;border-radius:16px;padding:32px;background:#fff}}
.head{{display:flex;justify-content:space-between;align-items:flex-start;border-bottom:1px solid #e2e8e5;padding-bottom:18px;margin-bottom:20px}}
.brand{{font-weight:800;font-size:20px;color:#0f6b5b}}
.badge{{display:inline-block;padding:6px 14px;border-radius:999px;font-weight:700;font-size:13px;background:#e7f4f1;color:#0f6b5b}}
.grid{{display:grid;grid-template-columns:160px 1fr;gap:8px 16px;font-size:13.5px;margin-bottom:20px}}
.grid dt{{color:#566762;font-weight:600}}
table{{width:100%;border-collapse:collapse;font-size:13px;margin:12px 0 22px}}
th,td{{text-align:left;padding:9px 10px;border-bottom:1px solid #e2e8e5}}
th{{background:#f8faf9;color:#566762}}
.hash{{font-family:ui-monospace,Consolas,monospace;font-size:11.5px;background:#f8faf9;padding:10px 12px;border-radius:8px;word-break:break-all;border:1px solid #e2e8e5}}
.actions{{margin-bottom:16px;display:flex;gap:10px}}
.btn{{background:#0f6b5b;color:#fff;border:0;padding:8px 16px;border-radius:999px;font-weight:600;cursor:pointer}}
@media print{{.actions{{display:none}}}}
</style></head><body>
<div class="actions"><button class="btn" onclick="window.print()">Print / Save PDF</button></div>
<div class="cert">
  <div class="head">
    <div><div class="brand">Gramtics Compliance Certificate</div>
      <div style="font-size:12.5px;color:#566762">Pre-publication ad compliance audit record</div></div>
    <span class="badge">{html_esc(status_label)}</span>
  </div>
  <dl class="grid">
    <dt>Certificate ID</dt><dd><strong>{html_esc(payload['certificate_id'])}</strong></dd>
    <dt>Issued At (UTC)</dt><dd>{html_esc(payload['issued_at'])}</dd>
    <dt>Asset ID</dt><dd>{html_esc(payload['asset_id'])}</dd>
    <dt>Asset Type / Ref</dt><dd>{html_esc(str(payload['asset_type']))} · {html_esc(str(payload['external_ref'] or '—'))}</dd>
    <dt>Content SHA-256</dt><dd style="font-family:monospace;font-size:12px">{html_esc(str(payload['content_hash'] or '—'))}</dd>
    <dt>Engine Status / Risk</dt><dd>{html_esc(str(payload['compliance_status']))} (Risk {html_esc(str(payload['risk_score']))}/100)</dd>
  </dl>
  <h3 style="font-size:14px;margin-bottom:6px">Cited Policy Findings</h3>
  <table><thead><tr><th>Rule</th><th>Severity</th><th>Clause IDs</th><th>Matched Phrase</th></tr></thead>
  <tbody>{v_rows}</tbody></table>
  <h3 style="font-size:14px;margin-bottom:6px">Human Review Sign-Off (ReviewLens)</h3>
  {rev_html}
  <h3 style="font-size:14px;margin:18px 0 6px">Verification Digest (SHA-256)</h3>
  <div class="hash">{html_esc(cert_hash)}</div>
  <p style="font-size:11.5px;color:#566762;margin-top:16px">
    Generated by Gramtics (ZataOne Engine). This certificate documents automated policy evaluation and recorded human review decisions; it does not constitute formal legal representation.
  </p>
</div></body></html>"""
        return Response(content=html, media_type="text/html; charset=utf-8")
    finally:
        session.close()
