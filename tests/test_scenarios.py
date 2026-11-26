from __future__ import annotations

import json
from pathlib import Path

import pytest

from site_diag.inference.interpretation import categorize
from site_diag.inference.ranking import confidence, rank
from site_diag.services.diagnosis_service import DiagnosisService

_DATA = json.loads(
    (Path(__file__).parent / "data" / "reference_scenarios.json").read_text(
        encoding="utf-8"
    )
)
TOLERANCE: float = _DATA["tolerance"]
SCENARIOS: list[dict] = _DATA["scenarios"]


@pytest.fixture(scope="module")
def service(engine, thresholds) -> DiagnosisService:
    # diagnose() не обращается к БД, репозитории не нужны
    return DiagnosisService(engine, thresholds, None, None)  # type: ignore[arg-type]


def test_scenario_file_is_sane(engine):
    ids = [s["id"] for s in SCENARIOS]
    assert len(SCENARIOS) >= 10
    assert len(set(ids)) == len(ids)
    for s in SCENARIOS:
        unknown = set(s["symptoms"]) - engine.symptom_codes
        assert not unknown, f"{s['id']}: неизвестные симптомы {unknown}"


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s["id"])
def test_reference_scenario(scenario, engine, thresholds, service):
    codes = scenario["symptoms"]

    if codes:
        result = service.diagnose(codes)
        scores = {s.code: s.probability for s in result.scores}
        leader, leader_p = result.leader_code, result.confidence
        category, conflicts = result.certainty, result.conflicts
    else:
        # пустой ввод отклоняется на уровне сервиса; здесь проверяется движок
        ranked = rank(engine.posterior({}))
        conf = confidence(ranked)
        scores = {s.code: s.probability for s in ranked}
        leader, leader_p = conf.leader_code, conf.probability
        category, conflicts = categorize(conf, thresholds), ()

    assert sum(scores.values()) == pytest.approx(1.0, abs=1e-9)

    expected_leader = scenario.get("expected_leader")
    if expected_leader is not None:
        assert leader == expected_leader

    candidates = scenario.get("expected_leader_any")
    if candidates:
        assert leader in candidates
        # модель не различает эти причины: их вероятности совпадают
        probs = [scores[c] for c in candidates]
        assert max(probs) - min(probs) <= TOLERANCE

    if "expected_leader_probability" in scenario:
        assert leader_p == pytest.approx(
            scenario["expected_leader_probability"], abs=TOLERANCE
        )

    assert category == scenario["expected_category"]
    assert bool(conflicts) == scenario["expect_conflict"]
