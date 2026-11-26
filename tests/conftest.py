from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from site_diag.config import PROJECT_ROOT, Settings, load_settings
from site_diag.data.connection import Database
from site_diag.data.migrator import Migrator
from site_diag.exceptions import ConfigError
from site_diag.inference.engine import InferenceEngine
from site_diag.inference.interpretation import Thresholds, load_thresholds
from site_diag.inference.network_loader import load_network

SCENARIOS_PATH = Path(__file__).parent / "data" / "reference_scenarios.json"

# Таблицы с данными тестов. Справочники (roles, symptoms, causes)
# заполняет миграция 003 и между тестами не очищаются.
_DATA_TABLES = (
    "request_symptoms",
    "inference_results",
    "diagnosis_requests",
    "audit_log",
    "users",
)


# вывод: БД и .env не нужны

@pytest.fixture(scope="session")
def engine() -> InferenceEngine:
    model, version = load_network(PROJECT_ROOT / "model" / "site_failure_bn.json")
    return InferenceEngine(model, version)


@pytest.fixture(scope="session")
def thresholds() -> Thresholds:
    return load_thresholds(PROJECT_ROOT / "model" / "thresholds.json")


@pytest.fixture(scope="session")
def scenarios() -> list | dict:
    """Эталонные сценарии как есть из reference_scenarios.json."""
    with SCENARIOS_PATH.open(encoding="utf-8") as f:
        return json.load(f)


# БД: отдельная тестовая база

@pytest.fixture(scope="session")
def test_settings() -> Settings:
    """Настройки с именем БД <DB_NAME>_test. Без .env тесты БД пропускаются."""
    try:
        base = load_settings()
    except ConfigError as exc:
        pytest.skip(f"Нет конфигурации для тестов БД: {exc}")
    name = f"{base.db_name}_test"
    assert name != base.db_name  # рабочая БД не должна затрагиваться
    return dataclasses.replace(base, db_name=name)


@pytest.fixture(scope="session")
def test_db(test_settings: Settings) -> Iterator[Database]:
    """Чистая БД: создаётся, мигрируется до тестов, удаляется после сессии."""
    admin_dsn = dataclasses.replace(test_settings, db_name="postgres").dsn
    name = sql.Identifier(test_settings.db_name)

    def _recreate() -> None:
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=3) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(name))
            conn.execute(sql.SQL("CREATE DATABASE {}").format(name))

    try:
        _recreate()
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL недоступен (docker compose up -d?): {exc}")

    Migrator(test_settings.dsn, test_settings.migrations_dir).apply_pending()
    database = Database(test_settings.dsn)
    try:
        yield database
    finally:
        database.close()
        try:
            with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=3) as conn:
                conn.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(name)
                )
        except psycopg.Error:
            logging.getLogger(__name__).warning("Не удалось удалить тестовую БД")


@pytest.fixture
def db(test_db: Database) -> Iterator[Database]:
    """Тестовая БД с очисткой данных после каждого теста."""
    yield test_db
    with test_db.connection() as conn:
        conn.execute(
            sql.SQL("TRUNCATE {} RESTART IDENTITY CASCADE").format(
                sql.SQL(", ").join(sql.Identifier(t) for t in _DATA_TABLES)
            )
        )
