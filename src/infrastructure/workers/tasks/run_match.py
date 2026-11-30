"""
Tarea Celery: ejecuta el match de una versión de CV contra la JD del proceso.
Consume el normalized_cv asociado a la postulación y jd_raw_text de la JobDescription activa.
Guarda match_percentage, match_explanation (breakdown JSONB) y match_category.
"""

from __future__ import annotations

import json
import logging
import uuid

from openai import OpenAI
from sqlalchemy import create_engine, exists, func, select
from sqlalchemy.orm import selectinload, sessionmaker

from src.application.hiring_process.progress import sync_process_status_sync
from src.application.match.eligibility import MatchDescription, match_description_versions
from src.config import settings
from src.domain.candidate.state_machine import CandidateStateMachine
from src.domain.match.value_objects import MatchThresholds, MatchWeights
from src.infrastructure.ai.model_compat import DEFAULT_OPENAI_MODEL, chat_completion_options
from src.infrastructure.ai.prompts import build_match_messages
from src.infrastructure.cache.redis_client import (
    get_active_ai_model_sync,
    get_global_setting_dict_sync,
)
from src.infrastructure.costs import (
    calculate_openai_cost,
    extract_openai_usage,
    record_cost_sync,
)
from src.infrastructure.db.models import (
    CandidateStatus,
    HiringProcess,
    MatchCategory,
    OperationType,
    ProcessCandidate,
    ProcessStatus,
    ProfilingRun,
)
from src.infrastructure.workers.celery_app import celery_app

_engine = create_engine(settings.database_url_sync)
_SyncSession = sessionmaker(bind=_engine)
logger = logging.getLogger(__name__)


def _get_openai() -> OpenAI:
    return OpenAI(api_key=settings.openai_api_key)


def _call_openai_match(
    normalized_cv: dict,
    jd_text: str,
    weights: dict,
    thresholds: dict,
    system_prompt: str,
    model: str,
    client: OpenAI,
) -> tuple[dict, int, int, int, int, int, str]:
    """Llama a OpenAI con el prompt de match y retorna (resultado_json, tokens_in, tokens_out)."""
    messages = build_match_messages(
        normalized_cv=normalized_cv,
        jd_text=jd_text,
        weights=weights,
        thresholds=thresholds,
        system_prompt=system_prompt,
    )
    response = client.chat.completions.create(  # type: ignore[call-overload]
        model=model,
        messages=messages,
        response_format={"type": "json_object"},
        **chat_completion_options(model, temperature=0.1, max_tokens=4096),
    )
    result = json.loads(response.choices[0].message.content)
    tokens_in, tokens_out, cached_tokens, cache_write_tokens, reasoning_tokens = (
        extract_openai_usage(response)
    )
    return (
        result,
        tokens_in,
        tokens_out,
        cached_tokens,
        cache_write_tokens,
        reasoning_tokens,
        str(response.id),
    )


def execute_match(
    process_candidate_id: str,
    process_id: str,
    *,
    claim_id: uuid.UUID,
    jd_version: int | None = None,
    rematch: bool = False,
) -> dict:
    pc_uuid = uuid.UUID(process_candidate_id)
    proc_uuid = uuid.UUID(process_id)

    with _SyncSession() as db:
        pc = db.scalar(
            select(ProcessCandidate)
            .where(
                ProcessCandidate.id == pc_uuid,
                ProcessCandidate.process_id == proc_uuid,
            )
            .options(selectinload(ProcessCandidate.cv_version))
            .with_for_update()
        )

        if not pc:
            return {"skipped": "Postulación no encontrada en el proceso"}
        expected_status = CandidateStatus.MATCHED if rematch else CandidateStatus.MATCH_PENDING
        if pc.status != expected_status:
            return {"skipped": f"La postulación está en estado {pc.status}"}

        process = db.get(HiringProcess, proc_uuid)
        if not process:
            return {"skipped": "Proceso no encontrado"}
        if process.status in (ProcessStatus.CLOSED, ProcessStatus.ARCHIVED):
            return {"skipped": "El proceso está cerrado o archivado"}

        description = MatchDescription.from_versions(
            db.scalars(match_description_versions(proc_uuid)).all()
        )
        if description is None:
            return {"skipped": "El proceso necesita una descripción del cargo"}
        active_jd = description.active
        if jd_version is not None and jd_version != active_jd.version:
            return {"skipped": "La descripción del cargo cambió antes de iniciar el match"}
        evaluated_version = active_jd.version
        jd_text = active_jd.jd_raw_text

        cv_version = pc.cv_version
        if not cv_version or not cv_version.normalized_cv:
            return {"skipped": "El CV de la postulación aún no está analizado"}
        normalized_cv = cv_version.normalized_cv
        if rematch:
            has_profiling = db.scalar(
                select(exists().where(ProfilingRun.process_candidate_id == pc.id))
            )
            if not description.can_rematch(pc, bool(has_profiling)):
                return {"skipped": "La postulación no necesita o no admite un nuevo match"}
            pc.status = CandidateStateMachine.transition(
                expected_status, CandidateStatus.MATCH_PENDING
            )

        pc.status = CandidateStateMachine.transition(
            CandidateStatus(pc.status), CandidateStatus.MATCH_PROCESSING
        )
        pc.match_claim_id = claim_id
        db.commit()
        sync_process_status_sync(db, proc_uuid)
        db.commit()

        # Obtener pesos: override del proceso > default global
        if process.match_weights_override:
            weights = MatchWeights.from_dict(process.match_weights_override).to_dict()
        else:
            weights = MatchWeights.default().to_dict()

        # Obtener umbrales de clasificación (configurables desde ajustes, global)
        raw_thresholds = get_global_setting_dict_sync(
            db, "match_thresholds", MatchThresholds.default().to_dict()
        )
        thresholds = MatchThresholds.from_dict(raw_thresholds)

        from src.application.ai.process_prompt_resolver import get_effective_prompt_sync

        system_prompt = get_effective_prompt_sync(db, proc_uuid, "CV_MATCH").system_prompt_text
        model = get_active_ai_model_sync(db, "CV_MATCH", "OPENAI", DEFAULT_OPENAI_MODEL)

        # Llamar a OpenAI
        client = _get_openai()
        (
            match_result,
            tokens_in,
            tokens_out,
            cached_tokens,
            cache_write_tokens,
            reasoning_tokens,
            response_id,
        ) = _call_openai_match(
            normalized_cv=normalized_cv,
            jd_text=jd_text,
            weights=weights,
            thresholds=thresholds.to_dict(),
            system_prompt=system_prompt,
            model=model,
            client=client,
        )

        match_cost = calculate_openai_cost(
            model,
            tokens_in,
            tokens_out,
            cached_tokens,
            cache_write_tokens,
            reasoning_tokens,
        )
        with _SyncSession() as cost_db:
            record_cost_sync(
                cost_db,
                process_id=proc_uuid,
                candidate_id=pc.candidate_id,
                user_id=process.recruiter_id,
                operation_type=OperationType.CV_MATCH.value,
                provider="OPENAI",
                model_used=model,
                tokens_input=tokens_in,
                tokens_cached=cached_tokens,
                tokens_output=tokens_out,
                estimated_cost=match_cost.amount_usd,
                cost_source=match_cost.source,
                external_reference=f"openai:{response_id}",
                cost_breakdown=match_cost.breakdown,
            )
            cost_db.commit()

        # Parsear resultado
        overall_score = float(match_result.get("overall_score", 0))

        # match_category se calcula en Python con los umbrales configurados, no se confía en
        # el valor que devuelve el LLM — así un cambio de umbral en ajustes se refleja siempre
        # con exactitud, sin depender de que el modelo aplique bien la regla del prompt.
        match_category = MatchCategory(thresholds.category_for(overall_score))

        db.refresh(pc, with_for_update=True)
        if pc.status != CandidateStatus.MATCH_PROCESSING or pc.match_claim_id != claim_id:
            return {"skipped": "La postulación cambió durante el match"}
        db.refresh(process, with_for_update=True)

        # El resultado conserva la versión leída antes de llamar al proveedor.
        pc.match_percentage = round(overall_score, 2)
        pc.match_category = match_category.value
        pc.match_explanation = match_result
        pc.match_jd_version = evaluated_version
        pc.match_claim_id = None
        pc.status = CandidateStateMachine.transition(
            CandidateStatus(pc.status), CandidateStatus.MATCHED
        )

        db.flush()

        # La etapa agregada se deriva después de guardar el resultado, sin que
        # cada worker mantenga su propia versión del estado del proceso.
        remaining = db.execute(
            select(func.count(ProcessCandidate.id))
            .where(ProcessCandidate.process_id == proc_uuid)
            .where(
                ProcessCandidate.status.in_(
                    {
                        CandidateStatus.LOADED.value,
                        CandidateStatus.CV_PROCESSING.value,
                        CandidateStatus.MATCH_PENDING.value,
                        CandidateStatus.MATCH_PROCESSING.value,
                    }
                )
            )
        ).scalar()

        if remaining == 0:
            from src.application.notifications.service import create_notification_sync

            create_notification_sync(
                db,
                title="Match completado",
                description=f"Se completó la evaluación de match para el proceso '{process.name}'.",
                category="MATCH_COMPLETED",
                type="SUCCESS",
                process_id=proc_uuid,
                user_id=process.recruiter_id,
                link=f"/app/procesos/{proc_uuid}",
            )

        sync_process_status_sync(db, proc_uuid)

        from src.application.notifications.service import check_and_notify_budget_sync

        check_and_notify_budget_sync(db, proc_uuid)

        db.commit()

        return {
            "process_candidate_id": process_candidate_id,
            "candidate_id": str(pc.candidate_id),
            "overall_score": overall_score,
            "match_category": match_category.value,
            "status": "MATCHED",
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "estimated_cost_usd": float(match_cost.amount_usd),
        }


@celery_app.task(
    bind=True,
    max_retries=2,
    default_retry_delay=60,
    name="run_match",
)
def run_match(
    self,
    process_candidate_id: str,
    process_id: str,
    jd_version: int | None = None,
    rematch: bool = False,
) -> dict:
    claim_id = uuid.uuid4()
    try:
        return execute_match(
            process_candidate_id,
            process_id,
            claim_id=claim_id,
            jd_version=jd_version,
            rematch=rematch,
        )
    except Exception as exc:
        with _SyncSession() as db:
            try:
                pc = db.scalar(
                    select(ProcessCandidate)
                    .where(
                        ProcessCandidate.id == uuid.UUID(process_candidate_id),
                        ProcessCandidate.match_claim_id == claim_id,
                        ProcessCandidate.status == CandidateStatus.MATCH_PROCESSING,
                    )
                    .with_for_update()
                )
                if pc:
                    pc.status = CandidateStateMachine.transition(
                        CandidateStatus(pc.status),
                        CandidateStatus.MATCHED if rematch else CandidateStatus.MATCH_PENDING,
                    )
                    pc.match_claim_id = None
                    sync_process_status_sync(db, pc.process_id)
                    db.commit()
            except Exception:
                logger.exception("No se pudo liberar el match de %s", process_candidate_id)
        raise self.retry(exc=exc)
