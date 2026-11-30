import logging
import uuid
from collections.abc import Sequence
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.api.deps import RequireRecruiter, get_current_user
from src.application.hiring_process.progress import sync_process_status
from src.application.match.eligibility import (
    MatchDescription,
    match_candidates_with_profiling,
    match_description_versions,
)
from src.domain.shared.exceptions import (
    BusinessRuleException,
    ConflictException,
    NotFoundException,
    ServiceUnavailableException,
)
from src.infrastructure.db.database import get_db
from src.infrastructure.db.models import (
    CandidateStatus,
    HiringProcess,
    ProcessCandidate,
    ProcessStatus,
    User,
)

router = APIRouter(prefix="/processes", tags=["Match"])
logger = logging.getLogger(__name__)


class RematchRequest(BaseModel):
    mode: Literal["rematch"]
    jd_version: int = Field(ge=1)


@router.post("/{process_id}/match")
async def trigger_match(
    process_id: uuid.UUID,
    body: RematchRequest | None = None,
    current_user: User = RequireRecruiter,
    db: AsyncSession = Depends(get_db),
) -> dict:
    from src.infrastructure.workers.tasks.run_match import run_match

    process = await db.get(HiringProcess, process_id)
    if not process:
        raise NotFoundException("Proceso no encontrado")

    # RB-009
    if process.status in (ProcessStatus.CLOSED.value, ProcessStatus.ARCHIVED.value):
        raise BusinessRuleException(
            "RB-009: No se pueden ejecutar acciones en un proceso cerrado o archivado"
        )

    # RB-001
    description = MatchDescription.from_versions(
        (await db.scalars(match_description_versions(process_id))).all()
    )
    if not description:
        raise BusinessRuleException("RB-001: El proceso no tiene una Job Description activa")

    jd_version = description.active.version
    if body and body.jd_version != jd_version:
        raise ConflictException(
            "La descripción cambió. Revisa la nueva versión y vuelve a intentar."
        )

    candidates = select(ProcessCandidate).where(ProcessCandidate.process_id == process_id)
    eligible: Sequence[uuid.UUID]
    if body:
        profiled = set((await db.scalars(match_candidates_with_profiling(process_id))).all())
        matched = (
            await db.scalars(
                candidates.where(ProcessCandidate.status == CandidateStatus.MATCHED.value)
                .options(selectinload(ProcessCandidate.cv_version))
            )
        ).all()
        eligible = [pc.id for pc in matched if description.can_rematch(pc, pc.id in profiled)]
    else:
        eligible = (
            await db.scalars(
                candidates.with_only_columns(ProcessCandidate.id).where(
                    ProcessCandidate.status == CandidateStatus.MATCH_PENDING.value
                )
            )
        ).all()

    if not eligible:
        await sync_process_status(db, process_id)
        await db.commit()
        return {
            "process_id": str(process_id),
            "queued": 0,
            "message": (
                "No hay candidatos disponibles para volver a hacer match"
                if body
                else "No hay candidatos pendientes de match"
            ),
        }

    await db.commit()

    task_ids = []
    for candidate_id in eligible:
        try:
            if body:
                task = run_match.delay(str(candidate_id), str(process_id), jd_version, True)
            else:
                task = run_match.delay(str(candidate_id), str(process_id))
        except Exception:
            logger.exception("No se pudo publicar el match de %s", candidate_id)
            continue
        task_ids.append(
            {
                "process_candidate_id": str(candidate_id),
                "task_id": task.id,
            }
        )

    if not task_ids:
        raise ServiceUnavailableException("No se pudo iniciar el match. Vuelve a intentarlo.")

    return {
        "process_id": str(process_id),
        "queued": len(task_ids),
        "tasks": task_ids,
        "failed": len(eligible) - len(task_ids),
    }


@router.get("/{process_id}/match/status")
async def match_status(
    process_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    result = await db.execute(select(HiringProcess).where(HiringProcess.id == process_id))
    process: HiringProcess | None = result.scalar_one_or_none()

    if not process:
        raise NotFoundException("Proceso no encontrado")

    progress = await sync_process_status(db, process_id)
    await db.commit()
    counts = progress.counts
    total = counts["total_cvs"]
    matched = counts["matched"]
    pending = counts["match_pending"]
    processing = counts["cv_processing"]
    error = counts["cv_errors"]
    progress_pct = round((matched / total * 100), 1) if total > 0 else 0
    is_complete = (
        counts["cv_pending"] == 0
        and counts["match_pending"] == 0
        and counts["match_processing"] == 0
    )

    return {
        "process_id": str(process_id),
        "process_status": progress.process_status,
        "total_candidates": total,
        "matched": matched,
        "match_pending": pending,
        "cv_processing": processing,
        "errors": error,
        "progress_pct": progress_pct,
        "is_complete": is_complete,
    }
