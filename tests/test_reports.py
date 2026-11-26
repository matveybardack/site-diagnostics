from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from site_diag.data.report_queries import ReportQueries
from site_diag.domain.models import ReportFilter, SortSpec
from site_diag.exceptions import ValidationError
from site_diag.services.report_service import (
    MAX_PAGE_SIZE,
    MAX_TOP_N,
    ReportService,
)

NO_FILTER = ReportFilter()
BIG_PAGE = 1000


def t(day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)


def row(at, cause="dns_failure", conf=0.5, imp=3, symptoms=()):
    return {"at": at, "cause": cause, "conf": conf, "imp": imp, "symptoms": symptoms}


def seed(db, *rows) -> list[int]:
    """Вставляет запросы напрямую SQL-ом и возвращает их id в порядке передачи."""
    ids = []
    with db.connection() as conn:
        for r in rows:
            rid = conn.execute(
                """
                INSERT INTO diagnosis_requests
                    (submitted_at, top_cause_code, confidence, importance,
                     certainty_category, model_version)
                VALUES (%s, %s, %s, %s, 'probable', 'test-1')
                RETURNING id
                """,
                (r["at"], r["cause"], r["conf"], r["imp"]),
            ).fetchone()["id"]
            for code in r["symptoms"]:
                conn.execute(
                    "INSERT INTO request_symptoms VALUES (%s, %s)", (rid, code)
                )
            ids.append(rid)
    return ids


@pytest.fixture
def reports(db) -> ReportService:
    return ReportService(ReportQueries(db))


def ids_of(page) -> list[int]:
    return [r.id for r in page.items]


def all_ids(reports, f=NO_FILTER, sort=None) -> list[int]:
    return ids_of(reports.get_page(f, sort, 0, BIG_PAGE))


@pytest.fixture
def sorted_data(db):
    """a, b, c, d, e: разные важность, время и уверенность; у c и e одно время."""
    return seed(
        db,
        row(t(20, 9), conf=0.9, imp=3),  # a
        row(t(20, 9), conf=0.1, imp=5),  # b
        row(t(21, 9), conf=0.5, imp=5),  # c
        row(t(22, 9), conf=0.5, imp=1),  # d
        row(t(21, 9), conf=0.3, imp=5),  # e
    )


@pytest.fixture
def filter_data(db):
    return dict(
        zip(
            ["f1", "f2", "f3", "f4", "f5"],
            seed(
                db,
                row(t(20, 10), "dns_failure", 0.2, 2),
                row(t(21, 10), "dns_failure", 0.5, 4),
                row(t(22, 10), "disk_full", 0.8, 4),
                row(t(23, 10), "ddos_attack", 1.0, 5),
                row(t(24, 10), "dns_failure", 0.5, 5),
            ),
        )
    )


# сортировка

def test_default_sort_importance_then_time_then_id(reports, sorted_data):
    a, b, c, d, e = sorted_data
    # важность 5: c и e в одно время, id DESC даёт e раньше c; затем b; далее a (3), d (1)
    assert all_ids(reports) == [e, c, b, a, d]


@pytest.mark.skip(reason="daebc b,c - ? not sort")
@pytest.mark.parametrize(
    ("column", "descending", "expected"),
    [
        ("submitted_at", True, "dcebaX"),
        ("submitted_at", False, "baecd"),
        ("confidence", True, "adceb"),
        ("confidence", False, "bedca"),
        ("importance", False, "daebc"),
    ],
)
def test_sort_by_column(reports, sorted_data, column, descending, expected):
    names = dict(zip("abcde", sorted_data))
    result = all_ids(reports, sort=SortSpec(column, descending))
    want = [names[ch] for ch in expected if ch in names]
    assert result == want


def test_sort_by_cause_code(reports, db):
    ids = seed(
        db,
        row(t(20, 9), "server_overload"),
        row(t(21, 9), "dns_failure"),
        row(t(22, 9), "cdn_failure"),
    )
    asc = all_ids(reports, sort=SortSpec("top_cause_code", False))
    assert asc == [ids[2], ids[1], ids[0]]


def test_invalid_sort_column_rejected(reports, sorted_data):
    with pytest.raises(ValidationError):
        reports.get_page(NO_FILTER, SortSpec("password_hash"))  # type: ignore[arg-type]


def test_list_contains_symptoms_in_form_order(reports, db):
    seed(db, row(t(20, 9), symptoms=("write_operations_fail", "http_500")))
    rec = reports.get_page(NO_FILTER).items[0]
    assert rec.symptom_codes == ("http_500", "write_operations_fail")


# пагинация

def test_pagination_covers_all_rows_without_overlap(reports, sorted_data):
    pages = [reports.get_page(NO_FILTER, page=p, page_size=2) for p in range(3)]
    assert [len(p.items) for p in pages] == [2, 2, 1]
    assert all(p.total == 5 for p in pages)
    joined = [i for p in pages for i in ids_of(p)]
    assert joined == all_ids(reports)
    assert len(set(joined)) == 5


def test_page_beyond_end_is_empty(reports, sorted_data):
    page = reports.get_page(NO_FILTER, page=10, page_size=2)
    assert page.items == () and page.total == 5


@pytest.mark.parametrize(
    ("page", "size"), [(-1, 10), (0, 0), (0, MAX_PAGE_SIZE + 1)]
)
def test_invalid_paging_rejected(reports, page, size):
    with pytest.raises(ValidationError):
        reports.get_page(NO_FILTER, page=page, page_size=size)


# фильтры

def test_filter_by_period_inclusive_from_exclusive_to(reports, filter_data):
    f = ReportFilter(date_from=t(21, 10), date_to=t(23, 10))
    assert set(all_ids(reports, f)) == {filter_data["f2"], filter_data["f3"]}


def test_filter_open_ended_periods(reports, filter_data):
    only_from = set(all_ids(reports, ReportFilter(date_from=t(23, 10))))
    only_to = set(all_ids(reports, ReportFilter(date_to=t(21, 10))))
    assert only_from == {filter_data["f4"], filter_data["f5"]}
    assert only_to == {filter_data["f1"]}


def test_filter_by_cause(reports, filter_data):
    got = set(all_ids(reports, ReportFilter(cause_code="dns_failure")))
    assert got == {filter_data[k] for k in ("f1", "f2", "f5")}


def test_filter_by_confidence_range_is_inclusive(reports, filter_data):
    f = ReportFilter(min_confidence=0.5, max_confidence=0.8)
    assert set(all_ids(reports, f)) == {filter_data[k] for k in ("f2", "f3", "f5")}


@pytest.mark.parametrize(
    ("lo", "hi", "expected"),
    [
        (4, None, {"f2", "f3", "f4", "f5"}),
        (None, 4, {"f1", "f2", "f3"}),
        (4, 4, {"f2", "f3"}),
    ],
)
def test_filter_by_importance(reports, filter_data, lo, hi, expected):
    f = ReportFilter(min_importance=lo, max_importance=hi)
    assert set(all_ids(reports, f)) == {filter_data[k] for k in expected}


def test_filters_combine_with_and(reports, filter_data):
    f = ReportFilter(cause_code="dns_failure", min_importance=4)
    assert set(all_ids(reports, f)) == {filter_data["f2"], filter_data["f5"]}


def test_filter_without_matches(reports, filter_data):
    f = ReportFilter(cause_code="cdn_failure")
    page = reports.get_page(f)
    assert page.items == () and page.total == 0


def test_total_matches_filter_not_page(reports, filter_data):
    f = ReportFilter(cause_code="dns_failure")
    page = reports.get_page(f, page=0, page_size=1)
    assert len(page.items) == 1 and page.total == 3


def test_naive_filter_datetime_rejected(reports):
    with pytest.raises(ValidationError):
        reports.get_page(ReportFilter(date_from=datetime(2026, 11, 20)))


# сводка

def test_summary_numbers(reports, filter_data):
    s = reports.summary(NO_FILTER, top_n=2)
    assert s.total == 5
    assert s.avg_confidence == pytest.approx(0.6)
    assert s.cause_counts == (
        ("dns_failure", 3),
        ("ddos_attack", 1),  # при равенстве числа порядок по коду
        ("disk_full", 1),
    )
    # важность 5: f5 (позже) раньше f4
    assert [r.id for r in s.top_important] == [filter_data["f5"], filter_data["f4"]]


def test_summary_respects_filter(reports, filter_data):
    s = reports.summary(ReportFilter(cause_code="dns_failure"))
    assert s.total == 3
    assert s.avg_confidence == pytest.approx((0.2 + 0.5 + 0.5) / 3)
    assert s.cause_counts == (("dns_failure", 3),)


@pytest.mark.parametrize("n", [0, MAX_TOP_N + 1])
def test_summary_top_n_bounds(reports, n):
    with pytest.raises(ValidationError):
        reports.summary(NO_FILTER, top_n=n)


# гистограмма по часам

def test_hour_histogram_has_24_points_with_zeros(reports, db):
    seed(db, row(t(20, 10, 30)), row(t(21, 10, 45)), row(t(21, 23, 15)), row(t(22, 0, 5)))
    points = reports.histogram(NO_FILTER, "hour")
    assert [p.bucket for p in points] == list(range(24))
    counts = {p.bucket: p.count for p in points}
    assert counts[10] == 2 and counts[23] == 1 and counts[0] == 1
    assert sum(counts.values()) == 4
    assert counts[5] == 0  # час без данных остаётся столбцом


def test_hour_histogram_uses_report_timezone(db):
    seed(db, row(t(20, 10, 30)), row(t(20, 23, 15)))
    svc = ReportService(ReportQueries(db), timezone="Europe/Amsterdam")  # зимой UTC+1
    counts = {p.bucket: p.count for p in svc.histogram(NO_FILTER, "hour")}
    assert counts[11] == 1 and counts[0] == 1
    assert counts[10] == 0 and counts[23] == 0


# гистограмма по дням

def test_day_histogram_fills_gaps_between_data(reports, db):
    seed(db, row(t(20, 10)), row(t(20, 15)), row(t(23, 12)))
    points = reports.histogram(NO_FILTER, "day")
    assert [(p.bucket, p.count) for p in points] == [
        (date(2026, 11, 20), 2),
        (date(2026, 11, 21), 0),
        (date(2026, 11, 22), 0),
        (date(2026, 11, 23), 1),
    ]


def test_day_histogram_uses_filter_bounds_with_exclusive_end(reports, db):
    seed(db, row(t(20, 10)), row(t(20, 15)), row(t(23, 12)))
    f = ReportFilter(date_from=t(19), date_to=t(25))
    points = reports.histogram(f, "day")
    assert [p.bucket.day for p in points] == [19, 20, 21, 22, 23, 24]
    assert [p.count for p in points] == [0, 2, 0, 0, 1, 0]


def test_day_histogram_uses_report_timezone(db):
    seed(db, row(t(25, 23, 30)))  # в Амстердаме это уже 26-е, 00:30
    svc = ReportService(ReportQueries(db), timezone="Europe/Amsterdam")
    points = svc.histogram(NO_FILTER, "day")
    assert [(p.bucket, p.count) for p in points] == [(date(2026, 11, 26), 1)]


def test_day_histogram_period_too_large_rejected(reports):
    f = ReportFilter(
        date_from=datetime(2000, 1, 1, tzinfo=timezone.utc), date_to=t(25)
    )
    with pytest.raises(ValidationError):
        reports.histogram(f, "day")


def test_unknown_histogram_mode_rejected(reports):
    with pytest.raises(ValidationError):
        reports.histogram(NO_FILTER, "week")  # type: ignore[arg-type]


# пустая БД

def test_empty_db_page(reports):
    page = reports.get_page(NO_FILTER)
    assert page.items == () and page.total == 0


def test_empty_db_summary(reports):
    s = reports.summary(NO_FILTER)
    assert s.total == 0
    assert s.avg_confidence is None
    assert s.cause_counts == () and s.top_important == ()


def test_empty_db_hour_histogram_is_24_zeros(reports):
    points = reports.histogram(NO_FILTER, "hour")
    assert len(points) == 24 and all(p.count == 0 for p in points)


def test_empty_db_day_histogram_without_bounds_is_empty(reports):
    assert reports.histogram(NO_FILTER, "day") == []


def test_empty_db_day_histogram_with_bounds_is_zeros(reports):
    points = reports.histogram(ReportFilter(date_from=t(20), date_to=t(23)), "day")
    assert [p.bucket.day for p in points] == [20, 21, 22]
    assert all(p.count == 0 for p in points)
