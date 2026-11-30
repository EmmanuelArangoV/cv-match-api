import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import Select, select
from sqlalchemy.orm import load_only

from src.infrastructure.db.models import (
    CandidateStatus,
    JobDescription,
    ProcessCandidate,
    ProfilingRun,
)

MatchFreshness = Literal["CURRENT", "OUTDATED", "UNKNOWN"]


def _match_text(text: str) -> str:
    return text.replace("\r\n", "\n").strip()


@dataclass(frozen=True)
class MatchDescription:
    active: JobDescription
    equivalent_versions: frozenset[int]
    has_other_text: bool

    @classmethod
    def from_versions(cls, versions: Sequence[JobDescription]) -> "MatchDescription | None":
        if not versions:
            return None
        active = max(versions, key=lambda jd: jd.version)
        active_text = _match_text(active.jd_raw_text)
        equivalent_versions = frozenset(
            jd.version for jd in versions if _match_text(jd.jd_raw_text) == active_text
        )
        return cls(active, equivalent_versions, len(equivalent_versions) < len(versions))

    def freshness(self, candidate: ProcessCandidate) -> MatchFreshness | None:
        if candidate.match_jd_version is not None:
            return (
                "CURRENT"
                if candidate.match_jd_version in self.equivalent_versions
                else "OUTDATED"
            )
        if candidate.match_category is None and not candidate.match_explanation:
            return None
        return "UNKNOWN" if self.has_other_text else "CURRENT"

    def can_rematch(self, candidate: ProcessCandidate, has_profiling_history: bool) -> bool:
        return (
            candidate.status == CandidateStatus.MATCHED
            and self.freshness(candidate) in ("OUTDATED", "UNKNOWN")
            and bool(candidate.cv_version.normalized_cv)
            and candidate.whatsapp_sent_at is None
            and not has_profiling_history
        )


def match_description_versions(process_id: uuid.UUID) -> Select[tuple[JobDescription]]:
    return (
        select(JobDescription)
        .where(JobDescription.process_id == process_id)
        .options(load_only(JobDescription.version, JobDescription.jd_raw_text))
    )


def match_candidates_with_profiling(process_id: uuid.UUID) -> Select[tuple[uuid.UUID]]:
    return (
        select(ProfilingRun.process_candidate_id)
        .join(ProcessCandidate, ProcessCandidate.id == ProfilingRun.process_candidate_id)
        .where(ProcessCandidate.process_id == process_id)
        .distinct()
    )
