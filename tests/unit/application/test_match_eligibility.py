import pytest

from src.application.match.eligibility import MatchDescription
from src.infrastructure.db.models import (
    CandidateCVVersion,
    CandidateStatus,
    JobDescription,
    ProcessCandidate,
)


@pytest.mark.parametrize(
    ("matched_version", "versions", "expected"),
    [
        (1, ["Python", "Go"], "OUTDATED"),
        (2, ["Python", "Go"], "CURRENT"),
        (1, ["Python\r\nPostgres", "Python\nPostgres "], "CURRENT"),
        (None, ["Python"], "CURRENT"),
        (None, ["Python", "Go"], "UNKNOWN"),
    ],
)
def test_match_freshness(matched_version, versions, expected):
    description = MatchDescription.from_versions(
        [JobDescription(version=i, jd_raw_text=jd) for i, jd in enumerate(versions, 1)]
    )
    candidate = ProcessCandidate(
        match_jd_version=matched_version, match_explanation={"summary": "QA"}
    )
    assert description is not None
    assert description.freshness(candidate) == expected


def test_rematch_requires_a_previous_result_and_no_profiling():
    description = MatchDescription.from_versions(
        [
            JobDescription(version=1, jd_raw_text="Python"),
            JobDescription(version=2, jd_raw_text="Go"),
        ]
    )
    assert description is not None
    candidate = ProcessCandidate(
        status=CandidateStatus.MATCHED,
        cv_version=CandidateCVVersion(normalized_cv={"full_name": "QA"}),
    )
    assert description.freshness(candidate) is None
    assert not description.can_rematch(candidate, False)
    candidate.match_jd_version = 1
    assert description.can_rematch(candidate, False)
    assert not description.can_rematch(candidate, True)
    candidate.status = CandidateStatus.SELECTED_FOR_PROFILING
    assert not description.can_rematch(candidate, False)
