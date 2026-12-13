"""LLM provider 选择逻辑测试。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from src.config import AppConfig
from src.llm_client import (
    _gemini_models,
    _model_version_key,
    _suggested_model_from_error,
    _is_retryable_llm_error,
    _search_attempts,
    available_providers,
    call_with_auto_provider,
)


def _config(
    *,
    cursor_api_key: str | None = None,
    gemini_api_key: str | None = None,
) -> AppConfig:
    return AppConfig(
        root_dir=Path("/tmp/daily_book_push"),
        cursor_api_key=cursor_api_key,
        gemini_api_key=gemini_api_key,
    )


def test_available_providers_cursor_only() -> None:
    config = _config(cursor_api_key="cursor_key")
    assert available_providers(config) == ["cursor"]


def test_available_providers_gemini_only() -> None:
    config = _config(gemini_api_key="gemini_key")
    assert available_providers(config) == ["gemini"]


def test_available_providers_cursor_first() -> None:
    config = _config(cursor_api_key="cursor_key", gemini_api_key="gemini_key")
    assert available_providers(config) == ["cursor", "gemini"]


def test_available_providers_none() -> None:
    config = _config()
    assert available_providers(config) == []


def test_call_with_auto_provider_none_configured() -> None:
    config = _config()
    assert call_with_auto_provider(
        config=config,
        system_prompt="sys",
        user_prompt="user",
    ) is None


@patch("src.llm_client.cursor_completion")
def test_call_with_auto_provider_uses_cursor(mock_cursor) -> None:
    mock_cursor.return_value = "cursor result"
    config = _config(cursor_api_key="cursor_key", gemini_api_key="gemini_key")

    result = call_with_auto_provider(
        config=config,
        system_prompt="sys",
        user_prompt="user",
    )

    assert result == "cursor result"
    mock_cursor.assert_called_once()


@patch("src.llm_client._call_gemini_with_fallback")
@patch("src.llm_client.cursor_completion")
def test_call_with_auto_provider_falls_back_to_gemini(mock_cursor, mock_gemini) -> None:
    mock_cursor.side_effect = RuntimeError("cursor down")
    mock_gemini.return_value = "gemini result"
    config = _config(cursor_api_key="cursor_key", gemini_api_key="gemini_key")

    result = call_with_auto_provider(
        config=config,
        system_prompt="sys",
        user_prompt="user",
    )

    assert result == "gemini result"
    mock_cursor.assert_called_once()
    mock_gemini.assert_called_once()


@patch("src.llm_client._call_gemini_with_fallback")
def test_call_with_auto_provider_gemini_only(mock_gemini) -> None:
    mock_gemini.return_value = "gemini only"
    config = _config(gemini_api_key="gemini_key")

    result = call_with_auto_provider(
        config=config,
        system_prompt="sys",
        user_prompt="user",
    )

    assert result == "gemini only"
    mock_gemini.assert_called_once()


def test_is_retryable_llm_error_detects_503() -> None:
    exc = RuntimeError('litellm.ServiceUnavailableError: GeminiException - {"code": 503}')
    assert _is_retryable_llm_error(exc) is True


def test_is_retryable_llm_error_ignores_auth_error() -> None:
    exc = RuntimeError("401 invalid api key")
    assert _is_retryable_llm_error(exc) is False


def test_gemini_models_manual_config_wins() -> None:
    config = AppConfig(
        root_dir=Path("/tmp/daily_book_push"),
        gemini_model="gemini/gemini-3.8-flash",
        gemini_model_fallback="gemini/gemini-3.5-flash-lite",
    )
    assert _gemini_models(config) == [
        "gemini/gemini-3.8-flash",
        "gemini/gemini-3.5-flash-lite",
    ]


def test_gemini_models_ignores_deprecated_config() -> None:
    # workflow 里写死的旧默认值已下线，应被忽略并转自动发现
    config = AppConfig(
        root_dir=Path("/tmp/daily_book_push"),
        gemini_api_key="test-key",
        gemini_model="gemini/gemini-2.5-flash",
        gemini_model_fallback="gemini/gemini-2.0-flash",
    )
    discovered = ["gemini/gemini-3.8-flash"]
    with patch("src.llm_client._discover_gemini_models", return_value=discovered):
        assert _gemini_models(config) == discovered


def test_gemini_models_auto_discovers_when_unconfigured() -> None:
    config = AppConfig(
        root_dir=Path("/tmp/daily_book_push"),
        gemini_api_key="test-key",
        gemini_model="",
        gemini_model_fallback=None,
    )
    discovered = ["gemini/gemini-3.8-flash", "gemini/gemini-3.5-flash-lite"]
    with patch("src.llm_client._discover_gemini_models", return_value=discovered):
        assert _gemini_models(config) == discovered


def test_gemini_models_fallback_when_discovery_fails() -> None:
    config = AppConfig(
        root_dir=Path("/tmp/daily_book_push"),
        gemini_api_key="test-key",
        gemini_model="",
        gemini_model_fallback=None,
    )
    with patch("src.llm_client._discover_gemini_models", return_value=[]):
        models = _gemini_models(config)
    assert models and all(m.startswith("gemini/gemini-3") for m in models)


def test_model_version_key_orders_newest_first() -> None:
    names = [
        "gemini/gemini-2.0-flash",
        "gemini/gemini-3.5-flash-lite",
        "gemini/gemini-2.5-flash",
        "gemini/gemini-3.8-flash",
    ]
    assert sorted(names, key=_model_version_key, reverse=True) == [
        "gemini/gemini-3.8-flash",
        "gemini/gemini-3.5-flash-lite",
        "gemini/gemini-2.5-flash",
        "gemini/gemini-2.0-flash",
    ]


def test_suggested_model_from_404_error() -> None:
    exc = RuntimeError(
        "404 This model models/gemini-2.5-flash is no longer available to new users. "
        "Please update your code to use models/gemini-3.5-flash-lite for the latest features."
    )
    assert _suggested_model_from_error(exc) == "gemini/gemini-3.5-flash-lite"
    assert _suggested_model_from_error(RuntimeError("401 invalid")) is None


def test_search_attempts_prefers_search_then_plain() -> None:
    assert _search_attempts(True, "gemini/gemini-2.5-flash") == [True, False]
    assert _search_attempts(False, "gemini/gemini-2.5-flash") == [False]

