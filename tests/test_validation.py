from __future__ import annotations

import pytest

from site_diag.exceptions import ValidationError
from site_diag.inference.evidence import PRESENT, build_evidence, find_conflicts
from site_diag.services.diagnosis_service import (
    DEFAULT_MAX_FREE_TEXT,
    DiagnosisService,
)


@pytest.fixture(scope="module")
def service(engine, thresholds) -> DiagnosisService:
    return DiagnosisService(engine, thresholds, None, None)  # type: ignore[arg-type]


# build_evidence

def test_evidence_marks_selected_as_present(engine):
    ev = build_evidence(["http_500", "slow_loading"], engine.symptom_codes)
    assert ev == {"http_500": PRESENT, "slow_loading": PRESENT}


def test_evidence_does_not_add_unselected(engine):
    ev = build_evidence(["http_500"], engine.symptom_codes)
    assert set(ev) == {"http_500"}  # остальные симптомы не «absent», а просто не вводятся


def test_evidence_deduplicates_and_sorts(engine):
    ev = build_evidence(["slow_loading", "http_500", "http_500"], engine.symptom_codes)
    assert list(ev) == ["http_500", "slow_loading"]


def test_evidence_empty_input_gives_empty_dict(engine):
    assert build_evidence([], engine.symptom_codes) == {}


def test_evidence_unknown_code_rejected(engine):
    with pytest.raises(ValidationError, match="no_such_symptom"):
        build_evidence(["http_500", "no_such_symptom"], engine.symptom_codes)


@pytest.mark.parametrize("bad", [None, 5, ("http_500",)])
def test_evidence_non_string_code_rejected(engine, bad):
    with pytest.raises(ValidationError):
        build_evidence([bad], engine.symptom_codes)


# DiagnosisService.validate

def test_validate_accepts_regular_input(service):
    service.validate(["http_500"], "Страница отдаёт 500 после входа")
    service.validate(["http_500", "slow_loading"])


def test_validate_empty_selection_rejected(service):
    with pytest.raises(ValidationError, match="хотя бы один симптом"):
        service.validate([])


def test_validate_empty_selection_with_text_still_rejected(service):
    with pytest.raises(ValidationError):
        service.validate([], "только текст, без симптомов")


def test_validate_string_instead_of_list_rejected(service):
    # "http_500" как строка разобралась бы по буквам
    with pytest.raises(ValidationError):
        service.validate("http_500")


def test_validate_unknown_code_rejected(service):
    with pytest.raises(ValidationError, match="no_such_symptom"):
        service.validate(["no_such_symptom"])


def test_validate_text_at_limit_accepted(service):
    service.validate(["http_500"], "a" * DEFAULT_MAX_FREE_TEXT)


def test_validate_text_over_limit_rejected(service):
    with pytest.raises(ValidationError, match=str(DEFAULT_MAX_FREE_TEXT)):
        service.validate(["http_500"], "a" * (DEFAULT_MAX_FREE_TEXT + 1))


def test_validate_text_length_ignores_surrounding_whitespace(service):
    service.validate(["http_500"], "  " + "a" * DEFAULT_MAX_FREE_TEXT + "\n\n")


def test_validate_none_text_accepted(service):
    service.validate(["http_500"], None)


def test_validate_non_string_text_rejected(service):
    with pytest.raises(ValidationError):
        service.validate(["http_500"], 123)  # type: ignore[arg-type]


def test_validate_custom_text_limit(engine, thresholds):
    svc = DiagnosisService(
        engine, thresholds, None, None, max_free_text_length=10  # type: ignore[arg-type]
    )
    svc.validate(["http_500"], "a" * 10)
    with pytest.raises(ValidationError):
        svc.validate(["http_500"], "a" * 11)


# diagnose применяет ту же валидацию

def test_diagnose_empty_rejected(service):
    with pytest.raises(ValidationError):
        service.diagnose([])


def test_diagnose_unknown_code_rejected(service):
    with pytest.raises(ValidationError):
        service.diagnose(["no_such_symptom"])


def test_diagnose_long_text_rejected(service):
    with pytest.raises(ValidationError):
        service.diagnose(["http_500"], "a" * (DEFAULT_MAX_FREE_TEXT + 1))


# конфликты

def test_find_conflicts_detects_pair(thresholds):
    found = find_conflicts(["site_unreachable", "http_502"], thresholds.conflicts)
    assert found == (("site_unreachable", "http_502"),)


def test_find_conflicts_independent_of_input_order(thresholds):
    found = find_conflicts(["http_502", "site_unreachable"], thresholds.conflicts)
    assert found == (("site_unreachable", "http_502"),)


def test_find_conflicts_single_symptom_of_pair_is_fine(thresholds):
    assert find_conflicts(["site_unreachable"], thresholds.conflicts) == ()
    assert find_conflicts(["http_502", "http_503"], thresholds.conflicts) == ()


def test_find_conflicts_empty_input(thresholds):
    assert find_conflicts([], thresholds.conflicts) == ()


def test_find_conflicts_reports_every_pair_once(thresholds):
    codes = ["site_unreachable", "http_502", "http_503", "http_502"]
    found = find_conflicts(codes, thresholds.conflicts)
    assert found == (
        ("site_unreachable", "http_502"),
        ("site_unreachable", "http_503"),
    )


def test_find_conflicts_deduplicates_config_pairs():
    pairs = [("a", "b"), ("a", "b")]
    assert find_conflicts(["a", "b"], pairs) == (("a", "b"),)


def test_every_configured_conflict_is_detected(thresholds):
    for a, b in thresholds.conflicts:
        assert find_conflicts([a, b], thresholds.conflicts) == ((a, b),)


def test_diagnose_with_conflict_warns_but_does_not_fail(service):
    result = service.diagnose(["site_unreachable", "http_502"])
    assert result.conflicts == (("site_unreachable", "http_502"),)
    assert sum(s.probability for s in result.scores) == pytest.approx(1.0, abs=1e-9)


def test_diagnose_without_conflict_has_empty_conflicts(service):
    assert service.diagnose(["http_500"]).conflicts == ()
