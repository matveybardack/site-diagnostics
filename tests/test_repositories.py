from __future__ import annotations

from datetime import datetime, timezone

import psycopg.errors as pg
import pytest

from site_diag.data.diagnosis_repository import DiagnosisRepository
from site_diag.data.reference_repository import ReferenceRepository
from site_diag.data.user_repository import MAX_LOGIN_LENGTH, UserRepository
from site_diag.domain.models import CauseScore, DiagnosisResult
from site_diag.exceptions import DuplicateLoginError, ValidationError

SUBMITTED = datetime(2026, 11, 26, 10, 30, tzinfo=timezone.utc)
ALL_TABLES = (
    "users", "diagnosis_requests", "request_symptoms",
    "inference_results", "audit_log",
)


# вспомогательное

@pytest.fixture
def refs(db) -> ReferenceRepository:
    return ReferenceRepository(db)


@pytest.fixture
def users(db) -> UserRepository:
    return UserRepository(db)


@pytest.fixture
def diag(db) -> DiagnosisRepository:
    return DiagnosisRepository(db)


def make_result(
    engine,
    leader: str = "dns_failure",
    confidence: float = 0.7,
    certainty: str = "probable",
    importance: int = 4,
) -> DiagnosisResult:
    """Результат с вероятностями всех причин модели: лидер + равные доли остальным."""
    others = [c for c in engine.cause_codes if c != leader]
    share = (1.0 - confidence) / len(others)
    scores = [CauseScore(leader, confidence)] + [CauseScore(c, share) for c in others]
    return DiagnosisResult(
        scores=tuple(scores),
        leader_code=leader,
        confidence=confidence,
        certainty=certainty,  # type: ignore[arg-type]
        importance=importance,
        explanation=(),
        model_version="test-1",
    )


def count(db, table: str) -> int:
    with db.connection() as conn:
        return conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


def insert_request(conn, **over) -> int:
    values = {
        "submitted_at": SUBMITTED,
        "top_cause_code": "dns_failure",
        "confidence": 0.5,
        "importance": 3,
        "certainty_category": "probable",
        "model_version": "test-1",
    } | over
    cols = ", ".join(values)
    marks = ", ".join(["%s"] * len(values))
    return conn.execute(
        f"INSERT INTO diagnosis_requests ({cols}) VALUES ({marks}) RETURNING id",
        tuple(values.values()),
    ).fetchone()["id"]


# справочники

def test_symptoms_match_model_and_form_order(refs, engine):
    symptoms = refs.list_symptoms()
    assert {s.code for s in symptoms} == set(engine.symptom_codes)
    orders = [s.sort_order for s in symptoms]
    assert orders == sorted(orders) and len(set(orders)) == len(orders)
    assert all(s.label and s.group for s in symptoms)


def test_causes_match_model_and_severity(refs, engine, thresholds):
    causes = refs.list_causes()
    assert {c.code for c in causes} == set(engine.cause_codes)
    assert [c.code for c in causes] == sorted(c.code for c in causes)
    assert {c.code: c.base_severity for c in causes} == thresholds.severity


# пользователи

def test_create_and_get_user(users):
    created = users.create_user("admin1", "hash-1", "admin")
    found = users.get_by_login("admin1")
    assert found is not None
    assert (found.id, found.login, found.role) == (created.id, "admin1", "admin")
    assert found.password_hash == "hash-1"


def test_roles_are_distinguished(users):
    users.create_user("op", "h", "operator")
    assert users.get_by_login("op").role == "operator"


def test_get_unknown_user_returns_none(users):
    assert users.get_by_login("nobody") is None


def test_login_is_stripped(users):
    users.create_user("  padded  ", "h", "operator")
    assert users.get_by_login("padded") is not None
    assert users.get_by_login(" padded ") is not None


def test_duplicate_login_rejected(users):
    users.create_user("dup", "h", "admin")
    with pytest.raises(DuplicateLoginError):
        users.create_user("dup", "h2", "operator")


@pytest.mark.parametrize("login", ["", "   ", "x" * (MAX_LOGIN_LENGTH + 1)])
def test_invalid_login_rejected(users, login):
    with pytest.raises(ValidationError):
        users.create_user(login, "h", "admin")


def test_max_length_login_accepted(users):
    users.create_user("x" * MAX_LOGIN_LENGTH, "h", "admin")


def test_empty_password_hash_rejected(users):
    with pytest.raises(ValidationError):
        users.create_user("u", "", "admin")


def test_unknown_role_rejected(users, db):
    with pytest.raises(ValidationError):
        users.create_user("u", "h", "superuser")
    assert count(db, "users") == 0


def test_password_hash_not_in_repr(users):
    user = users.create_user("u", "SECRET-HASH", "admin")
    assert "SECRET-HASH" not in repr(user)


# сохранение запроса

def test_save_and_get_roundtrip(diag, engine):
    result = make_result(engine, "site_db_failure", 0.66, "established", 5)
    rid = diag.save(
        result, ["write_operations_fail", "db_error_in_page"], SUBMITTED, "  текст  "
    )

    rec = diag.get_by_id(rid)
    assert rec is not None
    assert rec.id == rid
    assert rec.submitted_at == SUBMITTED
    assert rec.free_text == "текст"
    assert rec.top_cause_code == "site_db_failure"
    assert rec.confidence == pytest.approx(0.66)
    assert rec.importance == 5
    assert rec.certainty_category == "established"
    assert rec.model_version == "test-1"
    # симптомы в порядке справочника: db_error_in_page (10) раньше write_operations_fail (15)
    assert rec.symptom_codes == ("db_error_in_page", "write_operations_fail")
    # вероятности всех причин, по убыванию
    assert len(rec.scores) == len(engine.cause_codes)
    assert rec.scores[0] == CauseScore("site_db_failure", pytest.approx(0.66))
    probs = [s.probability for s in rec.scores]
    assert probs == sorted(probs, reverse=True)
    assert sum(probs) == pytest.approx(1.0)


@pytest.mark.parametrize("text", [None, "", "   \n"])
def test_blank_free_text_stored_as_null(diag, engine, text):
    rid = diag.save(make_result(engine), ["http_500"], SUBMITTED, text)
    assert diag.get_by_id(rid).free_text is None


def test_duplicate_symptom_codes_are_collapsed(diag, engine):
    rid = diag.save(make_result(engine), ["http_500", "http_500"], SUBMITTED)
    assert diag.get_by_id(rid).symptom_codes == ("http_500",)


def test_naive_datetime_rejected(diag, engine, db):
    with pytest.raises(ValidationError):
        diag.save(make_result(engine), ["http_500"], datetime(2026, 11, 26, 10, 30))
    assert count(db, "diagnosis_requests") == 0


def test_get_missing_request_returns_none(diag):
    assert diag.get_by_id(999_999) is None


# транзакционность

def assert_nothing_saved(db):
    for table in ("diagnosis_requests", "request_symptoms", "inference_results"):
        assert count(db, table) == 0, f"{table} не пуста после отката"


def test_rollback_on_unknown_symptom(diag, engine, db):
    with pytest.raises(ValidationError):
        diag.save(make_result(engine), ["http_500", "no_such_symptom"], SUBMITTED)
    assert_nothing_saved(db)


def test_rollback_on_unknown_cause_in_scores(diag, engine, db):
    result = make_result(engine)
    broken = DiagnosisResult(
        scores=result.scores + (CauseScore("no_such_cause", 0.0),),
        leader_code=result.leader_code,
        confidence=result.confidence,
        certainty=result.certainty,
        importance=result.importance,
        explanation=result.explanation,
        model_version=result.model_version,
    )
    with pytest.raises(ValidationError):
        diag.save(broken, ["http_500"], SUBMITTED)
    assert_nothing_saved(db)


def test_rollback_on_unknown_leader(diag, engine, db):
    result = make_result(engine, leader="dns_failure")
    broken = DiagnosisResult(
        scores=result.scores,
        leader_code="no_such_cause",
        confidence=result.confidence,
        certainty=result.certainty,
        importance=result.importance,
        explanation=(),
        model_version="test-1",
    )
    with pytest.raises(ValidationError):
        diag.save(broken, ["http_500"], SUBMITTED)
    assert_nothing_saved(db)


def test_rollback_on_check_violation_in_last_table(diag, engine, db):
    """Сбой на самом последнем шаге (вероятность > 1) откатывает и родительскую запись."""
    result = make_result(engine)
    broken = DiagnosisResult(
        scores=result.scores[:-1] + (CauseScore(result.scores[-1].code, 1.5),),
        leader_code=result.leader_code,
        confidence=result.confidence,
        certainty=result.certainty,
        importance=result.importance,
        explanation=(),
        model_version="test-1",
    )
    with pytest.raises(pg.CheckViolation):
        diag.save(broken, ["http_500"], SUBMITTED)
    assert_nothing_saved(db)


def test_failed_save_does_not_block_next_save(diag, engine, db):
    with pytest.raises(ValidationError):
        diag.save(make_result(engine), ["no_such_symptom"], SUBMITTED)
    rid = diag.save(make_result(engine), ["http_500"], SUBMITTED)
    assert diag.get_by_id(rid) is not None
    assert count(db, "diagnosis_requests") == 1


# CHECK-ограничения

@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("confidence", -0.01),
        ("confidence", 1.01),
        ("importance", 0),
        ("importance", 6),
        ("certainty_category", "unknown"),
    ],
)
def test_requests_check_constraints(db, column, value):
    with pytest.raises(pg.CheckViolation):
        with db.connection() as conn:
            insert_request(conn, **{column: value})
    assert count(db, "diagnosis_requests") == 0


@pytest.mark.parametrize(
    ("column", "value"),
    [("confidence", 0.0), ("confidence", 1.0), ("importance", 1), ("importance", 5)],
)
def test_requests_check_boundaries_allowed(db, column, value):
    with db.connection() as conn:
        insert_request(conn, **{column: value})
    assert count(db, "diagnosis_requests") == 1


@pytest.mark.parametrize("probability", [-0.1, 1.1])
def test_probability_check(db, probability):
    with pytest.raises(pg.CheckViolation):
        with db.connection() as conn:
            rid = insert_request(conn)
            conn.execute(
                "INSERT INTO inference_results VALUES (%s, 'dns_failure', %s)",
                (rid, probability),
            )


def test_reference_check_constraints(db):
    bad_statements = [
        "INSERT INTO roles (code, label) VALUES ('guest', 'Гость')",
        "INSERT INTO causes VALUES ('x_cause', 'X', 0)",
        "INSERT INTO causes VALUES ('x_cause', 'X', 6)",
        "INSERT INTO causes VALUES ('Bad-Code', 'X', 3)",
        "INSERT INTO symptoms VALUES ('Bad Code', 'X', 'G', 999)",
        "INSERT INTO symptoms VALUES ('ok_code', 'X', 'G', 1)",  # sort_order занят
    ]
    for sql_text in bad_statements:
        with pytest.raises((pg.CheckViolation, pg.UniqueViolation)):
            with db.connection() as conn:
                conn.execute(sql_text)


def test_not_null_submitted_at(db):
    with pytest.raises(pg.NotNullViolation):
        with db.connection() as conn:
            insert_request(conn, submitted_at=None)


# ключи и каскады

def test_foreign_keys_enforced(db):
    with pytest.raises(pg.ForeignKeyViolation):
        with db.connection() as conn:
            insert_request(conn, top_cause_code="no_such_cause")
    with pytest.raises(pg.ForeignKeyViolation):
        with db.connection() as conn:
            rid = insert_request(conn)
            conn.execute(
                "INSERT INTO request_symptoms VALUES (%s, 'no_such_symptom')", (rid,)
            )


def test_request_symptom_primary_key(db):
    with pytest.raises(pg.UniqueViolation):
        with db.connection() as conn:
            rid = insert_request(conn)
            for _ in range(2):
                conn.execute(
                    "INSERT INTO request_symptoms VALUES (%s, 'http_500')", (rid,)
                )


def test_delete_request_cascades(diag, engine, db):
    rid = diag.save(make_result(engine), ["http_500", "slow_loading"], SUBMITTED)
    with db.connection() as conn:
        conn.execute("DELETE FROM diagnosis_requests WHERE id = %s", (rid,))
    assert_nothing_saved(db)


def test_deleting_user_keeps_audit_rows(users, db):
    user = users.create_user("audited", "h", "admin")
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO audit_log (event_type, user_id) VALUES ('login', %s)",
            (user.id,),
        )
        conn.execute("DELETE FROM users WHERE id = %s", (user.id,))
    with db.connection() as conn:
        row = conn.execute("SELECT user_id FROM audit_log").fetchone()
    assert row["user_id"] is None


def test_cleanup_between_tests_leaves_reference_data(db, refs):
    assert count(db, "users") == 0
    assert len(refs.list_causes()) == 10
    assert len(refs.list_symptoms()) == 15


def test_report_indexes_exist(db):
    expected = {
        "idx_requests_submitted_at",
        "idx_requests_top_cause",
        "idx_requests_importance_time",
        "idx_request_symptoms_symptom",
    }
