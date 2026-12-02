# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Home Kakeibo System Contributors

import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Optional

from src.common.config import APP_CONFIG
from src.common.database.postgresql import Postgresql


_request_connections = ContextVar("kakeibo_request_connections", default=None)


@contextmanager
def close_request_connections():
    """2026-12-03 Codex: 常駐 API で生成した接続を要求の完了時に閉じる。"""
    connections = []
    token = _request_connections.set(connections)
    try:
        yield
    finally:
        _request_connections.reset(token)
        for connection in reversed(connections):
            connection.close()


def create_database(db_path: Optional[str] = None, schema: str = "kakeibo"):
    """
    指定スキーマのPostgreSQLアダプターを作成する。

    Args:
        db_path (Optional[str]): 旧呼び出し互換のための未使用引数。
        schema (str): 接続先スキーマ。

    Returns:
        Postgresql: 指定スキーマに接続したアダプター。
    """
    _ = db_path
    database_config = APP_CONFIG.get("database", {}) or {}
    cloud_config = database_config.get("cloud", {}) or {}
    
    database_url = os.environ.get("KAKEIBO_DATABASE_URL") or cloud_config.get("url") or ""
    if not database_url:
        raise ValueError("KAKEIBO_DATABASE_URL is required for PostgreSQL.")

    initialize_env = os.environ.get("KAKEIBO_DATABASE_INITIALIZE")
    if initialize_env is None:
        initialize_schema = bool(cloud_config.get("initialize_schema", True))
    else:
        initialize_schema = initialize_env.lower() in ("1", "true", "yes", "on")

    database = Postgresql(
        database_url=database_url,
        initialize_schema=initialize_schema,
        schema=schema,
    )
    connections = _request_connections.get()
    if connections is not None:
        connections.append(database)
    return database
