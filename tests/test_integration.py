from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pytest

from site_diag.data.audit_repository import AuditEvent, AuditRepository
from site_diag.data.diagnosis_repository import DiagnosisRepository
from site_diag.data.reference_repository import ReferenceRepository
from site_diag.data.report_queries import ReportQueries
from site_diag.domain.models import DiagnosisResult, ReportFilter
from site_diag.exceptions import ValidationError
from site_diag.services.diagnosis_service import DiagnosisService
from site_diag.services.report_service import ReportService

NO_FILTER = ReportFilter()

_SCENARIOS = json.loads(
    (Path(__file__).parent / "data" / "reference_scenarios.json").read_text(
        encoding="utf-8"
    )
)["scenarios"]
# сквозные сценарии: с симптомами, однозначным лидером и без конфликтов
E2E = [
    s for s in _SCENARIOS
    if s["symptoms"] and s.get("expected_leader") and not s["expect_conflict"]
]


def at(day: int, hour: int = 10, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)


@dataclass(frozen=True)
class App:
    """Те же объекты, что собирает main.build_context, без Qt."""

    diagnosis: DiagnosisService
    reports: ReportService
    db: object


@pytest.fixture
def app(db, engine, thresholds) -> App:
    refs = ReferenceRepository(db)
    audit = AuditRepository(db)
    symptoms = refs.list_symptoms()
    causes = refs.list_causes()
    diagnosis = DiagnosisService(
        engine,
        thresholds,
        DiagnosisRepository(db),
        audit,
        symptom_labels={s.code: s.label for s in symptoms},
        cause_labels={c.code: c.label for c in causes},
        reference_repo=refs,
    )
    reports = ReportService(ReportQueries(db), audit)
    return App(diagnosis, reports, db)


def run(app: App, codes, submitted_at: datetime, text: str | None = None):
    """Диагностика + сохранение, как в DiagnosisView. Возвращает (результат, id)."""
    result = app.diagnosis.diagnose(codes, text)
    return result, app.diagnosis.save(result, codes, submitted_at, text)


def audit_rows(db) -> list[dict]:
    with db.connection() as conn:
        return conn.execute(
            "SELECT event_type, details FROM audit_log ORDER BY id"
        ).fetchall()


def table_count(db, table: str) -> int:
    with db.connection() as conn:
        return conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


# согласованность окружения

def test_real_reference_data_is_consistent_with_model(app):
    app.diagnosis.check_consistency()  # не бросает ModelError


# сквозной сценарий для каждого эталона

@pytest.mark.parametrize("scenario", E2E, ids=lambda s: s["id"])
def test_scenario_end_to_end(app, scenario):
    codes = scenario["symptoms"]
    submitted = at(26, 9, 15)

    result, rid = run(app, codes, submitted, "  описание проблемы  ")
    assert result.leader_code == scenario["expected_leader"]

    # запрос появился в отчёте и совпадает с введённым
    page = app.reports.get_page(NO_FILTER)
    assert page.total == 1
    rec = page.items[0]
    assert rec.id == rid
    assert rec.submitted_at == submitted
    assert rec.free_text == "описание проблемы"
    assert rec.top_cause_code == result.leader_code
    assert rec.confidence == pytest.approx(result.confidence)
    assert rec.importance == result.importance
    assert rec.certainty_category == result.certainty == scenario["expected_category"]
    assert set(rec.symptom_codes) == set(codes)
    assert rec.model_version == result.model_version

    # карточка воспроизводит исходный результат
    details = app.reports.get_page(NO_FILTER) and app.diagnosis.get_request_details(rid)
    assert details.explanation_note is None
    assert details.explanation == result.explanation
    assert [(s.code, s.probability) for s in details.record.scores] == [
        (s.code, pytest.approx(s.probability)) for s in result.scores
    ]
    assert sum(s.probability for s in details.record.scores) == pytest.approx(1.0)

    # сводка и аудит
    summary = app.reports.summary(NO_FILTER)
    assert summary.total == 1
    assert summary.cause_counts == ((result.leader_code, 1),)
    assert summary.avg_confidence == pytest.approx(result.confidence)
    events = [r["event_type"] for r in audit_rows(app.db)]
    assert events.count(AuditEvent.DIAGNOSIS_SAVED) == 1
    assert events.count(AuditEvent.REPORT_GENERATED) == 1


# несколько запросов в одном отчёт

def test_report_sorted_by_importance_and_aggregated(app):
    plan = [
        (["geo_typical_placeholder"], None),  # заменено ниже
    ]
    by_id = {s["id"]: s["symptoms"] for s in _SCENARIOS}
    runs = [
        run(app, by_id["geo_typical"], at(20, 9, 5)),
        run(app, by_id["overload_typical"], at(21, 9, 40)),
        run(app, by_id["dns_typical"], at(22, 14, 10)),
        run(app, by_id["db_typical"], at(23, 14, 50)),
    ]
    del plan

    # ожидаемый порядок: важность ↓, затем время ↓ (время растёт по списку runs)
    expected = [
        rid
        for _, rid in sorted(
            runs,
            key=lambda pair: (pair[0].importance, runs.index(pair)),
            reverse=True,
        )
    ]
    assert [r.id for r in app.reports.get_page(NO_FILTER).items] == expected
    importances = [r.importance for r in app.reports.get_page(NO_FILTER).items]
    assert importances == sorted(importances, reverse=True)
    assert len(set(importances)) > 1  # проверка осмысленна: важности различаются

    summary = app.reports.summary(NO_FILTER)
    assert summary.total == 4
    assert sum(n for _, n in summary.cause_counts) == 4
    assert summary.top_important[0].id == expected[0]

    # гистограмма по часам: 9 ч — два запроса, 14 ч — два
    hours = {p.bucket: p.count for p in app.reports.histogram(NO_FILTER, "hour")}
    assert hours[9] == 2 and hours[14] == 2 and sum(hours.values()) == 4

    # по дням: 20–23 ноября, по одному в день
    days = app.reports.histogram(NO_FILTER, "day")
    assert [(p.bucket.day, p.count) for p in days] == [(20, 1), (21, 1), (22, 1), (23, 1)]


def test_report_filters_apply_to_saved_requests(app):
    by_id = {s["id"]: s["symptoms"] for s in _SCENARIOS}
    dns, dns_id = run(app, by_id["dns_typical"], at(20))
    _, tls_id = run(app, by_id["tls_typical"], at(22))

    by_cause = app.reports.get_page(ReportFilter(cause_code=dns.leader_code))
    assert [r.id for r in by_cause.items] == [dns_id]

    by_period = app.reports.get_page(ReportFilter(date_from=at(21), date_to=at(23)))
    assert [r.id for r in by_period.items] == [tls_id]


def test_period_filter_uses_form_time_not_save_time(app):
    """Запрос, заполненный в прошлом, попадает в период заполнения, а не записи."""
    run(app, ["http_500"], at(1, 8))  # 1 ноября; сохранён «сейчас»
    in_past = ReportFilter(date_from=at(1, 0), date_to=at(2, 0))
    assert app.reports.get_page(in_past).total == 1
    today = ReportFilter(date_from=at(26, 0), date_to=at(27, 0))
    assert app.reports.get_page(today).total == 0


# краевые случаи сквозного пути

def test_conflicting_symptoms_are_saved_with_warning(app):
    result, rid = run(app, ["site_unreachable", "http_502"], at(26))
    assert result.conflicts == (("site_unreachable", "http_502"),)
    rec = app.diagnosis.get_request_details(rid).record
    assert set(rec.symptom_codes) == {"site_unreachable", "http_502"}


def test_invalid_input_saves_nothing(app):
    with pytest.raises(ValidationError):
        app.diagnosis.diagnose([])
    result = app.diagnosis.diagnose(["http_500"])
    with pytest.raises(ValidationError):
        app.diagnosis.save(result, [], at(26))
    with pytest.raises(ValidationError):
        app.diagnosis.save(result, ["no_such_symptom"], at(26))
    assert table_count(app.db, "diagnosis_requests") == 0
    assert table_count(app.db, "audit_log") == 0


def test_result_survives_failed_save(app):
    """Ошибка сохранения не портит рассчитанный результат: его можно сохранить повторно."""
    result = app.diagnosis.diagnose(["http_503", "http_504"])
    with pytest.raises(ValidationError):
        app.diagnosis.save(result, ["http_503"], datetime(2026, 11, 26, 10, 0))  # naive
    assert table_count(app.db, "diagnosis_requests") == 0

    rid = app.diagnosis.save(result, ["http_503", "http_504"], at(26))
    assert app.diagnosis.get_request_details(rid).record.top_cause_code == result.leader_code


def test_details_for_older_model_version_has_no_explanation(app):
    result = app.diagnosis.diagnose(["http_500"])
    old: DiagnosisResult = dataclasses.replace(result, model_version="old-0")
    rid = app.diagnosis.save(old, ["http_500"], at(26))

    details = app.diagnosis.get_request_details(rid)
    assert details.explanation == ()
    assert details.explanation_note and "old-0" in details.explanation_note
    assert details.record.model_version == "old-0"  # сохранённые данные не меняются


def test_details_of_missing_request(app):
    with pytest.raises(ValidationError):
        app.diagnosis.get_request_details(999_999)


def test_audit_event_has_request_reference(app):
    result, rid = run(app, ["db_error_in_page"], at(26))
    saved = [r for r in audit_rows(app.db) if r["event_type"] == AuditEvent.DIAGNOSIS_SAVED]
    assert len(saved) == 1
    assert saved[0]["details"]["request_id"] == rid
    assert saved[0]["details"]["leader"] == result.leader_code
