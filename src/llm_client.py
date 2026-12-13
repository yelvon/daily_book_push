"""LLM 调用封装：Cursor 优先，Gemini 备用。"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

import litellm
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from src.config import AppConfig
from src.cursor_client import completion as cursor_completion

logger = logging.getLogger(__name__)

# 仅当自动发现失败时使用的兜底模型（Google 在 404 报错中推荐的当前模型）
_FALLBACK_GEMINI_MODELS = ["gemini/gemini-3.5-flash-lite", "gemini/gemini-3.8-flash"]
# 已对新项目下线的模型：配置里即使写了也忽略，转自动发现
_DEPRECATED_GEMINI_MODELS = {"gemini/gemini-2.5-flash", "gemini/gemini-2.0-flash"}
_discovered_models_cache: Optional[List[str]] = None
_RETRYABLE_KEYWORDS = (
    "503",
    "429",
    "502",
    "500",
    "504",
    "unavailable",
    "rate limit",
    "rate_limit",
    "overloaded",
    "timeout",
    "timed out",
    "high demand",
    "resource exhausted",
    "service unavailable",
    "too many requests",
)


def available_providers(config: AppConfig) -> List[str]:
    providers: List[str] = []
    if config.cursor_api_key:
        providers.append("cursor")
    if config.gemini_api_key:
        providers.append("gemini")
    return providers


def _is_retryable_llm_error(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    msg = str(exc).lower()
    return any(keyword in msg for keyword in _RETRYABLE_KEYWORDS)


def _model_version_key(name: str) -> Tuple[Tuple[int, ...], int, int]:
    """flash 模型排序键：版本号越高越优先；同版本正式版优先于 preview，flash 优先于 flash-lite。"""
    m = re.search(r"gemini-(\d+(?:\.\d+)*)", name)
    version = tuple(int(x) for x in m.group(1).split(".")) if m else (0,)
    is_preview = 1 if ("preview" in name or "exp" in name) else 0
    is_lite = 1 if "lite" in name else 0
    return (version, -is_preview, -is_lite)


def _discover_gemini_models(api_key: str) -> List[str]:
    """向 Gemini API 查询该 key 实际可用的 flash 模型，按版本从新到旧排序。

    模型下线/上新时无需改配置；查询失败返回空列表，由调用方走兜底。
    """
    global _discovered_models_cache
    if _discovered_models_cache is not None:
        return _discovered_models_cache
    models: List[str] = []
    try:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models?pageSize=200&key="
            + urllib.parse.quote(api_key)
        )
        with urllib.request.urlopen(url, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        for item in payload.get("models", []):
            name = str(item.get("name", "")).removeprefix("models/")
            methods = item.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            if "flash" not in name:
                continue
            if any(bad in name for bad in ("image", "audio", "tts", "live", "embedding")):
                continue
            models.append(f"gemini/{name}")
        models.sort(key=lambda m: _model_version_key(m), reverse=True)
        if models:
            logger.info("Gemini 自动发现可用模型: %s", ", ".join(models[:5]))
    except Exception as exc:  # 发现失败不致命，走兜底模型
        logger.warning("Gemini 模型自动发现失败: %s", exc)
        models = []
    _discovered_models_cache = models
    return models


def _suggested_model_from_error(exc: BaseException) -> Optional[str]:
    """从 Google 404 报错中解析其推荐的替代模型，如 models/gemini-3.5-flash-lite。"""
    m = re.search(r"use models/(gemini-[\w.\-]+)", str(exc))
    return f"gemini/{m.group(1)}" if m else None


def _gemini_models(config: AppConfig) -> List[str]:
    # 手动配置（环境变量）优先；未配置则自动发现；发现失败用兜底模型
    models: List[str] = []
    for candidate in (config.gemini_model, config.gemini_model_fallback):
        if candidate and candidate not in models:
            if candidate in _DEPRECATED_GEMINI_MODELS:
                logger.info("配置的模型 %s 已下线，忽略并转自动发现", candidate)
                continue
            models.append(candidate)
    if not models and config.gemini_api_key:
        models = _discover_gemini_models(config.gemini_api_key)[:3]
    if not models:
        models = list(_FALLBACK_GEMINI_MODELS)
    return models


def _search_attempts(use_google_search: bool, model: str) -> List[bool]:
    if use_google_search and _supports_google_search(model):
        return [True, False]
    return [False]


@retry(
    retry=retry_if_exception(_is_retryable_llm_error),
    stop=stop_after_attempt(4),
    wait=wait_exponential(multiplier=2, min=2, max=30),
    reraise=True,
)
def _gemini_completion(
    *,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.7,
    max_tokens: int = 2048,
    use_google_search: bool = False,
) -> str:
    # 新模型在 LiteLLM 参数映射中可能不支持 temperature 等参数，自动丢弃而非报错
    litellm.drop_params = True
    kwargs: Dict[str, Any] = {
        "model": model,
        "api_key": api_key,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if use_google_search and _supports_google_search(model):
        kwargs["tools"] = [{"googleSearch": {}}]

    response = litellm.completion(**kwargs)
    content = response.choices[0].message.content
    if not content:
        raise ValueError("LLM 返回空内容")
    return content.strip()


def _supports_google_search(model: str) -> bool:
    return "gemini" in model.lower()


def _call_gemini_with_fallback(
    *,
    config: AppConfig,
    system_prompt: str,
    user_prompt: str,
    temperature: float,
    max_tokens: int,
    use_google_search: bool,
) -> str:
    last_error: Optional[Exception] = None
    queue = _gemini_models(config)
    tried: List[str] = []
    while queue:
        model = queue.pop(0)
        if model in tried:
            continue
        tried.append(model)
        for search in _search_attempts(use_google_search, model):
            try:
                return _gemini_completion(
                    api_key=config.gemini_api_key or "",
                    model=model,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    use_google_search=search,
                )
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Gemini 模型 %s 调用失败(search=%s): %s",
                    model,
                    search,
                    exc,
                )
                suggested = _suggested_model_from_error(exc)
                if suggested and suggested not in tried and suggested not in queue:
                    logger.info("按 Google 报错推荐，追加替代模型: %s", suggested)
                    queue.append(suggested)
                    break  # 当前模型已下线，不必再试 search=False
    if last_error:
        raise last_error
    raise ValueError("未配置可用的 Gemini 模型")


def call_with_auto_provider(
    *,
    config: AppConfig,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.7,
    max_tokens: int = 2048,
    use_google_search: bool = False,
) -> Optional[str]:
    providers = available_providers(config)
    if not providers:
        logger.error("未配置 CURSOR_API_KEY 或 GEMINI_API_KEY")
        return None

    for provider in providers:
        try:
            if provider == "cursor":
                return cursor_completion(
                    api_key=config.cursor_api_key or "",
                    model=config.cursor_model,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    cwd=config.root_dir,
                )
            return _call_gemini_with_fallback(
                config=config,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                use_google_search=use_google_search,
            )
        except Exception as exc:
            logger.warning("%s 调用失败，尝试下一个 provider: %s", provider, exc)

    return None
