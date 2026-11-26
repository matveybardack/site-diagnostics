from __future__ import annotations

import math

import pytest

from site_diag.domain.models import CauseScore
from site_diag.exceptions import InferenceError, ValidationError
from site_diag.inference.evidence import build_evidence
from site_diag.inference.interpretation import categorize, importance
from site_diag.inference.ranking import Confidence, confidence, rank


# загрузка модели

def test_model_loaded(engine, thresholds):
    assert engine.version.strip()
    assert len(engine.cause_codes) >= 8
    assert len(engine.symptom_codes) >= 12
    # причины в модели и тяжесть в thresholds.json описывают один набор
    assert set(engine.cause_codes) == set(thresholds.severity)
    # все симптомы из пар конфликтов существуют в модели
    in_conflicts = {s for pair in thresholds.conflicts for s in pair}
    assert in_conflicts <= engine.symptom_codes


# апостериорное распределение

def test_empty_evidence_gives_priors(engine):
    priors = engine.posterior({})
    assert tuple(priors) == engine.cause_codes
    assert sum(priors.values()) == pytest.approx(1.0, abs=1e-9)
    assert all(0.0 < p < 1.0 for p in priors.values())


@pytest.mark.parametrize(
    "codes",
    [
        ["http_500"],
        ["dns_error_in_browser", "reachable_by_ip_not_by_name"],
        ["http_503", "http_504", "slow_loading"],
        ["site_unreachable", "http_502"],  # противоречивый набор
    ],
)
def test_posterior_sums_to_one(engine, codes):
    post = engine.posterior(build_evidence(codes, engine.symptom_codes))
    assert set(post) == set(engine.cause_codes)
    assert sum(post.values()) == pytest.approx(1.0, abs=1e-9)
    assert all(0.0 <= p <= 1.0 and math.isfinite(p) for p in post.values())


@pytest.mark.parametrize(
    ("symptom", "cause"),
    [
        ("dns_error_in_browser", "dns_failure"),
        ("browser_cert_warning", "tls_cert_expired"),
        ("db_error_in_page", "site_db_failure"),
        ("started_after_release", "bad_release"),
        ("static_assets_missing", "cdn_failure"),
        ("unavailable_from_some_regions", "geo_ip_block"),
    ],
)
def test_typical_symptom_raises_cause_probability(engine, symptom, cause):
    prior = engine.posterior({})[cause]
    post = engine.posterior({symptom: "present"})[cause]
    assert post > prior


def test_more_specific_evidence_increases_leader(engine):
    one = engine.posterior({"dns_error_in_browser": "present"})["dns_failure"]
    two = engine.posterior(
        {"dns_error_in_browser": "present", "reachable_by_ip_not_by_name": "present"}
    )["dns_failure"]
    assert two > one


def test_unknown_symptom_rejected(engine):
    with pytest.raises(ValidationError):
        engine.posterior({"no_such_symptom": "present"})


def test_invalid_state_rejected(engine):
    with pytest.raises(ValidationError):
        engine.posterior({"http_500": "maybe"})


def test_evidence_possible_for_regular_input(engine):
    assert engine.evidence_possible({"http_500": "present", "http_503": "present"})


# ранжирование

def test_rank_sorts_descending():
    ranked = rank({"a": 0.2, "b": 0.5, "c": 0.3})
    assert [s.code for s in ranked] == ["b", "c", "a"]
    assert all(isinstance(s, CauseScore) for s in ranked)


def test_rank_tie_broken_by_code():
    ranked = rank({"zeta": 0.4, "alpha": 0.4, "mid": 0.2})
    assert [s.code for s in ranked] == ["alpha", "zeta", "mid"]


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"a": 0.5, "b": 0.6},          # сумма 1.1
        {"a": -0.1, "b": 1.1},         # вне [0, 1]
        {"a": float("nan"), "b": 1.0},  # не число
    ],
)
def test_rank_rejects_invalid_distribution(bad):
    with pytest.raises(InferenceError):
        rank(bad)


def test_confidence_two_causes():
    c = confidence(rank({"a": 0.7, "b": 0.3}))
    assert c.leader_code == "a"
    assert c.runner_up_code == "b"
    assert c.probability == pytest.approx(0.7)
    assert c.gap == pytest.approx(0.4)


def test_confidence_single_cause_gap_equals_probability():
    c = confidence(rank({"only": 1.0}))
    assert c.runner_up_code is None
    assert c.gap == pytest.approx(1.0)


def test_confidence_empty_raises():
    with pytest.raises(InferenceError):
        confidence([])


# пороги (established 0.60, probable 0.30, min_gap 0.15)

def _conf(p: float, gap: float) -> Confidence:
    return Confidence("x", p, "y", gap)


@pytest.mark.parametrize(
    ("p", "gap", "expected"),
    [
        (0.70, 0.40, "established"),
        (0.60, 0.15, "established"),   # ровно на границах
        (0.65, 0.05, "probable"),      # вероятность высокая, но разрыв мал
        (0.59, 0.50, "probable"),
        (0.30, 0.10, "probable"),      # ровно порог probable
        (0.29, 0.10, "insufficient"),
    ],
)
def test_categorize(thresholds, p, gap, expected):
    assert categorize(_conf(p, gap), thresholds) == expected


def test_categorize_empty_evidence_is_insufficient(engine, thresholds):
    conf = confidence(rank(engine.posterior({})))
    assert categorize(conf, thresholds) == "insufficient"


@pytest.mark.parametrize(
    ("leader", "p", "expected"),
    [
        ("site_db_failure", 0.90, 5),  # базовая тяжесть
        ("site_db_failure", 0.30, 5),  # ровно порог probable: без поправки
        ("site_db_failure", 0.20, 4),  # слабая уверенность: -1
        ("geo_ip_block", 0.10, 1),     # тяжесть 2 -> 1
    ],
)
def test_importance(thresholds, leader, p, expected):
    assert importance(leader, p, thresholds) == expected


def test_importance_never_below_one(thresholds):
    for cause in thresholds.severity:
        assert 1 <= importance(cause, 0.01, thresholds) <= 5


def test_importance_unknown_cause(thresholds):
    with pytest.raises(InferenceError):
        importance("no_such_cause", 0.9, thresholds)
