"""Enhanced LLM Router with config-based routing, prompt compression, and extensible provider support.

Features:
- Config-driven provider management (YAML-based)
- Prompt compression for token limit handling
- Extensible provider registry (cloud + local)
- Automatic fallback with rate limit awareness
- Per-provider rate limit tracking
- Dynamic provider registration
- Circuit breaker for failure isolation
- Health probe for provider availability
- Multi-key rotation pool
- Token budget prediction
- Kill Switch heuristic fallback
"""

import json
import logging
import os
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

# Langfuse monitoring - use lazy import to avoid circular dependency
from typing import TYPE_CHECKING, Any, Dict, List, Optional, TypeVar

from ..di import get_app_container
from ..schemas import (
    BookAnalysisOutput,
    ExtractionResult,
    FeedbackAnalysis,
    PairwiseJudgment,
    ParagraphAnnotation,
    QualityJudgment,
    TtsEditOutput,
)
from .circuit_breaker import CircuitBreaker
from .config_loader import LLMProvidersConfig, ProviderConfig, ProviderType, StageName
from .direct_client import DirectProviderClientConfig, DirectProviderType, create_direct_client
from .health_probe import HealthProbe
from .key_pool import KeyPoolManager
from .quota_registry import QuotaRegistry

# Lazy imports to avoid circular dependency with client.py
# from .client import LLMCallResult, LLMClient, create_client

if TYPE_CHECKING:
    pass

# trace_function is imported at runtime in the lazy decorator below

# Runtime imports will be done in functions

from .utils import LLMParseError


def _bounded_llm_call(func):
    """Serialize LLM calls according to the active hardware profile."""
    from functools import wraps

    @wraps(func)
    def wrapper(self, *args, **kwargs):
        gate = getattr(self, "_request_gate", None)
        if gate is None:
            return func(self, *args, **kwargs)
        with gate:
            return func(self, *args, **kwargs)

    return wrapper


def _lazy_trace_function(stage: str):
    """Lazy-loading decorator for trace_function to avoid import-time errors."""

    def decorator(func):
        from functools import wraps

        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                from ..monitoring.langfuse_client import trace_function

                return trace_function(name=func.__name__, stage=stage)(func)(*args, **kwargs)
            except Exception:  # noqa: BLE001 — langfuse 缺失或任何错误均无痕直跑
                return func(*args, **kwargs)

        return wrapper

    return decorator


# Hardware profile integration
from ..config.hardware_profile import HardwareProfile, get_hardware_profile

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass
class ModelConfig:
    """Configuration for a single model."""

    name: str
    provider: str = ""
    priority: int = 0
    enabled: bool = True
    max_daily_cost_usd: float = 10.0
    temperature: float = 0.1
    max_tokens: int = 4000
    max_tpm: int = 6000  # Tokens per minute limit
    max_rpm: int = 30  # Requests per minute limit


@dataclass
class StageRoutingConfig:
    """Routing configuration for a pipeline stage."""

    stage: str
    models: List[ModelConfig]  # Ordered by priority
    fallback_model: Optional[str] = None


@dataclass
class ProviderRateLimiter:
    """Rate limiter for a specific provider."""

    max_tpm: int = 6000
    max_rpm: int = 30
    _tokens_used: int = 0
    _requests_used: int = 0
    _window_start: float = field(default_factory=time.time)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def can_proceed(self, estimated_tokens: int) -> bool:
        with self._lock:
            now = time.time()
            if now - self._window_start >= 60:
                self._tokens_used = 0
                self._requests_used = 0
                self._window_start = now
            return self._tokens_used + estimated_tokens <= self.max_tpm and self._requests_used + 1 <= self.max_rpm

    def record_usage(self, tokens: int):
        with self._lock:
            self._tokens_used += tokens
            self._requests_used += 1


@dataclass
class CostTracker:
    """Tracks costs per model per day with thread safety."""

    _costs: Dict[str, Dict[date, float]] = field(default_factory=lambda: defaultdict(lambda: defaultdict(float)))
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _daily_limits: Dict[str, float] = field(default_factory=dict)
    _global_daily_limit: float = 10.0  # Global daily limit in USD
    _alert_threshold: float = 0.8

    def add_cost(self, model: str, cost_usd: float):
        today = date.today()
        with self._lock:
            self._costs[model][today] += cost_usd

    def get_daily_cost(self, model: str, day: Optional[date] = None) -> float:
        if day is None:
            day = date.today()
        with self._lock:
            return self._costs[model].get(day, 0.0)

    def get_total_daily_cost(self, day: Optional[date] = None) -> float:
        if day is None:
            day = date.today()
        with self._lock:
            total = 0.0
            for model_costs in self._costs.values():
                total += model_costs.get(day, 0.0)
            return total

    def set_daily_limit(self, model: str, limit_usd: float):
        with self._lock:
            self._daily_limits[model] = limit_usd

    def set_global_daily_limit(self, limit_usd: float):
        """Set the global daily cost limit across all providers."""
        with self._lock:
            self._global_daily_limit = limit_usd

    def is_global_limit_exceeded(self) -> bool:
        """Check if the global daily cost limit has been exceeded."""
        return self.get_total_daily_cost() >= self._global_daily_limit

    def is_limit_exceeded(self, model: str) -> bool:
        limit = self._daily_limits.get(model, float("inf"))
        current = self.get_daily_cost(model)
        # Also check global limit
        if self.is_global_limit_exceeded():
            return True
        return current >= limit

    def is_alert_threshold(self, model: str) -> bool:
        limit = self._daily_limits.get(model, float("inf"))
        current = self.get_daily_cost(model)
        return current >= limit * self._alert_threshold

    def get_status(self) -> Dict[str, Any]:
        today = date.today()
        with self._lock:
            status = {}
            for model in set(list(self._costs.keys()) + list(self._daily_limits.keys())):
                current = self._costs[model].get(today, 0.0)
                limit = self._daily_limits.get(model, None)
                status[model] = {
                    "daily_cost_usd": round(current, 6),
                    "daily_limit_usd": limit,
                    "limit_exceeded": current >= (limit or float("inf")),
                    "alert_triggered": limit and current >= limit * self._alert_threshold,
                    "usage_pct": round(current / limit * 100, 1) if limit else 0,
                }
            return status


# Backward compatibility shims (DEPRECATED)
# Use get_app_container().get(CostTracker) instead
def get_cost_tracker() -> CostTracker:
    """Deprecated: use get_app_container().get(CostTracker)"""
    from ..di import get_app_container

    return get_app_container().get(CostTracker)


def reset_cost_tracker():
    """Deprecated: use container.clear() or reset_app_container()"""
    from ..di import get_app_container

    container = get_app_container()
    container.unregister(CostTracker)
    container.register_singleton(CostTracker, CostTracker())


class PromptCompressor:
    """Compress prompts to fit within token limits."""

    def __init__(self, config: LLMProvidersConfig):
        self.config = config
        self.max_tokens = config.prompt_compression.max_input_tokens
        self.strategy = config.prompt_compression.truncate_strategy
        self.remove_few_shot = config.prompt_compression.remove_few_shot_when_long
        self.min_few_shot = config.prompt_compression.min_few_shot_examples
        self.schema_mode = config.prompt_compression.schema_injection_mode

    def estimate_tokens(self, text: str) -> int:
        """Rough token estimation (4 chars per token for Chinese, 3 for English)."""
        chinese = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
        total = len(text)
        return int(chinese / 4 + (total - chinese) / 3)

    # Gap A fix (2026-10-12): smart 截断曾把 annotate prompt 中段的「待标注段落
    # (含段落文本)」整节切掉, LLM 拿不到文本只能吐 neutral/0.5 最小合法对象
    # (两个 Run 全部 35+ 段标注被此截断毁掉)。含保护标记的节强制保留。
    PROTECT_MARKERS: tuple[str, ...] = (
        "文本：", "待标注段落", "paragraph_text", "Raw ASR", "原始文本", "原声",
        "待清洗", "待编辑", "切句列表",
    )

    def compress(
        self,
        prompt: str,
        schema_json: str,
        few_shot: str,
        protect_markers: tuple[str, ...] = (),
    ) -> tuple[str, int]:
        """Compress prompt to fit within token limits.

        protect_markers: 截断时强制保留的节标记 (任何 stage 的关键输入内容,
        如待标注段落文本)。为空时退化为原 smart 头尾切。
        """
        schema_tokens = self.estimate_tokens(schema_json)
        few_shot_tokens = self.estimate_tokens(few_shot)
        prompt_base_tokens = self.estimate_tokens(prompt)

        total = schema_tokens + few_shot_tokens + prompt_base_tokens

        if total <= self.max_tokens:
            return prompt, total

        # Need to compress
        if self.remove_few_shot and few_shot_tokens > 0:
            # Remove few-shot examples first
            few_shot = ""
            few_shot_tokens = 0
            total = schema_tokens + prompt_base_tokens

        if total > self.max_tokens:
            # Truncate prompt based on strategy
            if self.strategy == "head":
                # Keep beginning
                ratio = self.max_tokens / total
                keep_chars = int(len(prompt) * ratio * 0.9)
                prompt = prompt[:keep_chars] + "\n[截断...]"
            elif self.strategy == "tail":
                # Keep end
                ratio = self.max_tokens / total
                keep_chars = int(len(prompt) * ratio * 0.9)
                prompt = "[截断...]\n" + prompt[-keep_chars:]
            else:  # smart - keep both ends, protected sections exempt (Gap A fix)
                if protect_markers:
                    prompt = self._smart_compress_protected(
                        prompt, schema_tokens, few_shot_tokens, protect_markers
                    )
                else:
                    ratio = self.max_tokens / total
                    keep_chars = int(len(prompt) * ratio * 0.9)
                    half = keep_chars // 2
                    prompt = prompt[:half] + "\n[中间省略...]\n" + prompt[-half:]

        final_tokens = self.estimate_tokens(prompt) + schema_tokens + few_shot_tokens
        return prompt, final_tokens

    def _smart_compress_protected(
        self,
        prompt: str,
        schema_tokens: int,
        few_shot_tokens: int,
        protect_markers: tuple[str, ...],
    ) -> str:
        """Section-aware smart truncation: protected sections always survive.

        按 markdown 节 (``\\n## `` 标题分节) 切分: 含 protect_markers 的节全量
        保留 (按原顺序), 其余节拼接后做头尾保留直到预算内。保护区自身超预算
        时仅保其尾部 (文本在节首的风险远小于被整节切掉)。
        """
        import re

        sections = re.split(r"(?=\n## )", prompt)
        protected = [s for s in sections if any(m in s for m in protect_markers)]
        normal = [s for s in sections if not any(m in s for m in protect_markers)]

        protected_text = "".join(protected)
        protected_tokens = self.estimate_tokens(protected_text)
        budget = self.max_tokens - schema_tokens - few_shot_tokens - protected_tokens

        if budget <= 0:
            # 保护区就超预算: 保保护区尾部 (文本通常在节首之后)
            combined = protected_text
            ratio = max(
                0.1,
                (self.max_tokens - schema_tokens - few_shot_tokens) / max(protected_tokens, 1),
            )
            keep_chars = int(len(combined) * ratio * 0.9)
            return "[前部截断...]\n" + combined[-keep_chars:]

        normal_text = "".join(normal)
        normal_tokens = self.estimate_tokens(normal_text)
        if normal_tokens > budget:
            ratio = budget / normal_tokens
            keep_chars = int(len(normal_text) * ratio * 0.9)
            half = keep_chars // 2
            normal_text = normal_text[:half] + "\n[中间省略...]\n" + normal_text[-half:]

        return protected_text + normal_text


class LLMRouter:
    def __init__(
        self,
        config_path: str = None,
        hardware_profile: Optional[HardwareProfile] = None,
        cost_tracker: Optional[CostTracker] = None,
        quota_registry: Optional[QuotaRegistry] = None,
        mock_mode: bool = False,
    ):
        self.mock_mode = mock_mode
        self.clients = {}
        self.rate_limiters = {}
        # Per-router gate for cloud-hybrid free-tier stability. The hardware
        # profile can raise this deliberately; default remains single-flight.
        llm_config = hardware_profile.llm if hardware_profile is not None else None
        configured_concurrency = getattr(llm_config, "max_concurrency", 1)
        try:
            self.max_concurrency = max(1, int(os.getenv("LLM_MAX_CONCURRENCY", configured_concurrency)))
        except (TypeError, ValueError):
            self.max_concurrency = 1
        self._request_gate = threading.BoundedSemaphore(self.max_concurrency)

        # Dependency injection: use provided instances or fall back to container
        container = get_app_container()
        self.cost_tracker = cost_tracker or container.get(CostTracker)
        self.quota_registry = quota_registry or container.get(QuotaRegistry)

        # Load provider config
        self._config_path = config_path
        self.config = LLMProvidersConfig.load(config_path)

        # Hardware profile integration for stage-specific model routing
        self.hardware_profile = hardware_profile or get_hardware_profile()

        self.prompt_compressor = PromptCompressor(self.config)

        # Initialize Langfuse tracing - lazy import to avoid circular dependency
        self.langfuse_public_key = os.getenv("LANGFUSE_PUBLIC_KEY")
        self.langfuse_secret_key = os.getenv("LANGFUSE_SECRET_KEY")
        self.langfuse_host = os.getenv("LANGFUSE_HOST", "https://cloud.langfuse.com")
        self._langfuse_initialized = False
        self._init_langfuse()

        # Circuit breakers per provider
        self.circuit_breakers: Dict[str, CircuitBreaker] = {}

        # Health probe
        self.health_probe: Optional[HealthProbe] = None

        # Key pool manager
        self.key_pool = KeyPoolManager()

        # Free tier tracking (legacy, kept for backward compatibility)
        self._free_quota_success: Dict[str, int] = defaultdict(int)
        self._free_quota_fail: Dict[str, int] = defaultdict(int)

        # Direct provider clients cache (for providers with use_direct_sdk=True)
        self.direct_clients = {}

        # Initialize components for each provider
        for provider in self.config.get_all_enabled():
            self.rate_limiters[provider.name] = ProviderRateLimiter(
                max_tpm=provider.max_tokens_per_minute,
                max_rpm=provider.max_requests_per_minute,
            )
            self.circuit_breakers[provider.name] = CircuitBreaker(
                provider_name=provider.name,
                failure_threshold=3,
                recovery_timeout_s=120.0,
            )

            # Register key pool
            self.key_pool.register(
                provider_name=provider.name,
                primary_key_env=provider.api_key_env or "",
                pool_key_envs=provider.api_key_pool_env,
                strategy=provider.key_rotation_strategy,
            )

            # Load daily limits from config
            self.cost_tracker.set_daily_limit(provider.name, provider.max_daily_cost_usd)

        # Set global daily cost limit from config
        # Default $10/day, configurable via cost_control.daily_limit_usd in YAML
        try:
            cost_control = getattr(self.config, "cost_control", None)
            if cost_control and hasattr(cost_control, "daily_limit_usd"):
                self.cost_tracker.set_global_daily_limit(cost_control.daily_limit_usd)
        except AttributeError:
            pass  # Use default if config doesn't have cost_control

        # Initialize Langfuse lazy attributes
        self._langfuse_enabled_cached = False

        # Build per-provider runtime state (clients, limiters, circuit
        # breakers, key pool, health probe). Extracted so it can be re-run on
        # hot-reload without re-creating the router (see reload_config).
        self._rebuild_provider_runtime()

    def _rebuild_provider_runtime(self) -> None:
        """(Re)build all per-provider runtime components from ``self.config``.

        Safe to call repeatedly: clears and recreates clients, rate limiters,
        circuit breakers, key-pool registrations, cost limits and the health
        probe. Used by :meth:`reload_config` to apply provider changes made at
        runtime (e.g. via the dynamic provider-management API) without a restart.
        """
        # Reset runtime state
        self.clients.clear()
        self.rate_limiters.clear()
        self.circuit_breakers.clear()
        self.direct_clients.clear()
        # Fresh key-pool manager (clears all registered provider pools).
        self.key_pool = KeyPoolManager()

        # Initialize components for each provider
        for provider in self.config.get_all_enabled():
            self.rate_limiters[provider.name] = ProviderRateLimiter(
                max_tpm=provider.max_tokens_per_minute,
                max_rpm=provider.max_requests_per_minute,
            )
            self.circuit_breakers[provider.name] = CircuitBreaker(
                provider_name=provider.name,
                failure_threshold=3,
                recovery_timeout_s=120.0,
            )

            # Register key pool
            self.key_pool.register(
                provider_name=provider.name,
                primary_key_env=provider.api_key_env or "",
                pool_key_envs=provider.api_key_pool_env,
                strategy=provider.key_rotation_strategy,
            )

            # Load daily limits from config
            self.cost_tracker.set_daily_limit(provider.name, provider.max_daily_cost_usd)

        # Set global daily cost limit from config
        # Default $10/day, configurable via cost_control.daily_limit_usd in YAML
        try:
            cost_control = getattr(self.config, "cost_control", None)
            if cost_control and hasattr(cost_control, "daily_limit_usd"):
                self.cost_tracker.set_global_daily_limit(cost_control.daily_limit_usd)
        except AttributeError:
            pass  # Use default if config doesn't have cost_control

        # (Re)start health probe
        enabled_providers = self.config.get_all_enabled()
        if enabled_providers:
            self.health_probe = HealthProbe(
                providers=enabled_providers,
                interval_s=300.0,
                timeout_s=10.0,
            )
            try:
                self.health_probe.start()
            except (RuntimeError, OSError):
                logger.warning("Failed to start health probe")

    def reload_config(self, config_path: Optional[str] = None) -> None:
        """Hot-reload provider configuration without restarting the router.

        Re-reads ``LLMProvidersConfig`` (YAML by default, or ``config_path`` if
        given) and rebuilds all per-provider runtime state via
        :meth:`_rebuild_provider_runtime`. Provider changes made through the
        dynamic provider-management API therefore take effect on the next
        routing decision with no process restart.
        """
        if config_path is not None:
            self._config_path = config_path
        self.config = LLMProvidersConfig.load(self._config_path)
        self._rebuild_provider_runtime()
        logger.info(
            "[LLM Router] Hot-reloaded config: %d provider(s) enabled",
            len(self.config.get_all_enabled()),
        )

    def apply_provider_configs(self, providers: List[ProviderConfig]) -> None:
        """Push externally-managed provider configs into the live router.

        Replaces the active provider list with ``providers`` (typically built
        from the DB-backed dynamic provider table by the admin API) and rebuilds
        per-provider runtime state. This is the bridge that makes changes made
        through the provider-management UI take effect without a restart.
        """
        # Sort by priority (lower number = higher priority), matching load().
        self.config.providers = sorted(providers, key=lambda p: p.priority)
        self._rebuild_provider_runtime()
        logger.info(
            "[LLM Router] Applied %d provider config(s) from external source",
            len(self.config.providers),
        )

    def _init_langfuse(self):
        """Lazy initialization of Langfuse."""
        if self._langfuse_initialized:
            return
        try:
            from ..monitoring.langfuse_client import init_langfuse

            init_langfuse(
                public_key=self.langfuse_public_key,
                secret_key=self.langfuse_secret_key,
                host=self.langfuse_host,
                enabled=True,
            )
            self._langfuse_initialized = True
        except Exception as e:
            logger.warning(f"Failed to initialize Langfuse: {e}")

    def _is_langfuse_enabled(self) -> bool:
        """Check if Langfuse is enabled (cached)."""
        if not self._langfuse_enabled_cached:
            try:
                from ..monitoring.langfuse_client import is_enabled as langfuse_is_enabled

                self._langfuse_enabled_cached = langfuse_is_enabled()
            except Exception:  # noqa: BLE001 — 观测组件故障不得影响主流程
                self._langfuse_enabled_cached = False
        return self._langfuse_enabled_cached

    def get_client(self, provider: ProviderConfig):
        # Lazy import to avoid circular dependency
        from .client import LLMClient, create_client

        key = provider.name
        if key not in self.clients:
            # Initialize Langfuse if not already done
            if self.langfuse_public_key and self.langfuse_secret_key and not self._langfuse_initialized:
                self._init_langfuse()

            # Get API key from key pool (with rotation support)
            pool_key = self.key_pool.get_key(provider.name)
            if pool_key and provider.api_key_env:
                # Set API key in environment for LiteLLM to pick up
                os.environ[provider.api_key_env] = pool_key

            self.clients[key] = create_client(
                provider.get_litellm_model_name(),
                api_base=provider.base_url,
                api_key=pool_key or None,
                timeout=provider.timeout_seconds or None,  # 0 or None = no timeout
                extra_headers=provider.extra_params.get("extra_headers") if provider.extra_params else None,
                langfuse_public_key=self.langfuse_public_key,
                langfuse_secret_key=self.langfuse_secret_key,
                langfuse_host=self.langfuse_host,
                langfuse_enabled=self._is_langfuse_enabled(),
            )
        return self.clients[key]

    def get_direct_client(self, provider: ProviderConfig):
        """Get or create a direct provider client (bypasses LiteLLM)."""
        # Check if provider is configured for direct SDK
        if not provider.extra_params.get("use_direct_sdk", False):
            return None

        key = provider.name
        if key not in self.direct_clients:
            # Map ProviderType to DirectProviderType
            provider_type_map = {
                ProviderType.OPENAI: DirectProviderType.OPENAI,
                ProviderType.ANTHROPIC: DirectProviderType.ANTHROPIC,
                ProviderType.VLLM: DirectProviderType.OPENAI,
                ProviderType.OLLAMA: DirectProviderType.OLLAMA,
            }
            direct_type = provider_type_map.get(provider.provider)
            if not direct_type:
                logger.warning(f"Provider {provider.name} type {provider.provider} not supported for direct SDK")
                return None

            # Get API key from key pool
            pool_key = self.key_pool.get_key(provider.name)
            api_key = pool_key or provider.get_api_key()

            direct_config = DirectProviderClientConfig(
                provider=direct_type,
                model=provider.model,
                temperature=0.1,
                max_tokens=4000,
                timeout=provider.timeout_seconds or 60,
                api_base=provider.base_url,
                api_key=api_key,
                extra_headers=provider.extra_params.get("extra_headers") if provider.extra_params else None,
            )
            self.direct_clients[key] = create_direct_client(direct_config)
            logger.info(f"Created direct client for provider: {provider.name} ({direct_type.value})")

        return self.direct_clients[key]

    def _build_messages(self, stage: StageName, prompt: str, schema_json: str, few_shot: str) -> list[dict[str, str]]:
        """Build messages with explicit JSON output requirement."""
        system_content = (
            f"你是专业的有声书{stage.value}专家。"
            f"请严格按照 JSON Schema 输出，不要包含任何额外文本、解释或代码块标记。"
            f"输出必须是有效的 JSON 对象。"
        )
        return [
            {"role": "system", "content": system_content},
            {"role": "user", "content": prompt},
        ]

    def _get_few_shot(self, stage: StageName) -> str:
        return "（暂无示例）"

    def _get_schema_json(self, response_model) -> str:
        return json.dumps(response_model.model_json_schema(), ensure_ascii=False)

    def _apply_hardware_profile_routing(
        self,
        stage: str,
        providers: List[ProviderConfig],
        stage_models: List[Dict[str, Any]],
    ) -> List[ProviderConfig]:
        """Reorder and filter providers based on hardware profile stage model map.

        Args:
            stage: Pipeline stage name
            providers: Available providers from config
            stage_models: Hardware profile model mapping for this stage (list of dicts with provider, model, priority)

        Returns:
            Reordered and filtered list of providers
        """
        if not stage_models:
            return providers

        # Build a mapping of provider name -> config for quick lookup
        provider_map = {p.name: p for p in providers}

        # Build ordered list based on hardware profile priority
        ordered = []
        seen = set()

        for model_config in stage_models:
            provider_name = model_config.get("provider")
            model_name = model_config.get("model")
            priority = model_config.get("priority", 999)

            if provider_name in provider_map and provider_name not in seen:
                provider = provider_map[provider_name]
                # Update the model if specified in hardware profile
                if model_name:
                    # We can't easily change the model at runtime with LiteLLM
                    # But we can note the preferred model
                    provider.extra_params = provider.extra_params or {}
                    provider.extra_params["hardware_profile_model"] = model_name
                    provider.extra_params["hardware_profile_priority"] = priority
                ordered.append(provider)
                seen.add(provider_name)

        # Add remaining providers not in hardware profile (lower priority)
        for p in providers:
            if p.name not in seen:
                ordered.append(p)

        return ordered

    def _heuristic_fallback(
        self, stage: str, response_model, segment_id: str, paragraph_index: int = 0, **context
    ) -> Optional[Any]:
        """Kill Switch: pure rule-based fallback when ALL LLM providers fail.

        Returns a valid instance matching the response_model for each stage.

        Args:
            stage: Pipeline stage name
            response_model: Pydantic model class for the expected output
            segment_id: The segment ID being processed (REQUIRED for judge stage)
            **context: Additional context
        """
        from ..monitoring.langfuse_client import span

        with span(
            "router.heuristic_fallback",
            metadata={"stage": stage, "segment_id": segment_id},
        ) as s:
            logger.warning(
                f"All LLM providers failed for stage {stage} (segment_id={segment_id}), using heuristic fallback"
            )

            if stage == "analyze":
                # Return a valid BookAnalysisOutput for analyze stage
                from ..schemas import BookMeta, CharacterVoiceBinding, EmotionSnapshot

                result = BookAnalysisOutput(
                    book_meta=BookMeta(
                        title="Unknown Book",
                        author="Unknown Author",
                        genre="小说",
                        difficulty="B",
                        language="zh",
                        era="现代",
                        total_chapters_estimated=10,
                    ),
                    character_voice_map=[
                        CharacterVoiceBinding(
                            canonical_name="旁白",
                            aliases=[],
                            gender="neutral",
                            age_range="adult",
                            suggested_voice_id="kokoro_narrator",
                            sample_quote="这是旁白的样本文本。",
                        )
                    ],
                    emotion_snapshots=[
                        EmotionSnapshot(
                            chapter=1,
                            dominant_emotion="neutral",
                            intensity=0.5,
                            notes="启发式兜底：无法获取LLM分析结果",
                        )
                    ],
                    story_line_summary="启发式兜底：无法获取LLM分析结果，使用默认故事大纲。这是一个关于主角在未知世界中探索冒险、克服重重困难、最终实现自我成长与超越的励志故事。故事包含丰富的情感变化、生动的场景描写和深刻的主题内涵，适合有声书演绎。",
                    global_style_notes="启发式兜底：使用默认文风备注，保持平实叙述风格，对话自然流畅。",
                )
            elif stage == "annotate":
                result = ParagraphAnnotation(
                    paragraph_index=paragraph_index,
                    speaker_canonical_name="_narrator_",
                    is_dialogue=False,
                    emotion="neutral",
                    emotion_intensity=0.5,
                    speech_rate=1.0,
                    pitch_shift_semitones=0,
                    pause_before_ms=300,
                    pause_after_ms=500,
                    confidence=0.2,
                    difficulty="B",
                    needs_sfx=False,
                    sfx_tags=[],
                    notes="heuristic_fallback_no_llm_available",
                )
            elif stage == "edit":
                result = TtsEditOutput(
                    edited_text="这是模拟编辑后的文本，用于测试。",
                    changes_made=["heuristic_fallback_no_llm_available"],
                    forbidden_content_removed=[],
                    confidence=0.8,
                    rationale="All LLM providers unavailable, using heuristic fallback",
                )
            elif stage == "judge":
                # segment_id is now a REQUIRED parameter
                if response_model == PairwiseJudgment:
                    result = PairwiseJudgment(
                        segment_id=segment_id,
                        winner="tie",
                        confidence=0.5,
                        dimension_scores={},
                        reasoning={},
                        overall_reasoning="Heuristic fallback: all LLM providers unavailable",
                        statistical_significance=None,
                        p_value=None,
                        effect_size=None,
                        judge_model="heuristic_fallback",
                        judge_prompt_version="pairwise_v1",
                    )
                else:
                    result = QualityJudgment(
                        segment_id=segment_id,
                        speaker_clarity=0.5,
                        emotion_match=0.5,
                        prosody_naturalness=0.5,
                        text_audio_alignment=0.5,
                        overall_score=0.5,
                        issues=["wrong_speaker"],
                        fix_suggestions=[],
                        needs_regeneration=True,
                        contract_version=1,
                        judge_model="heuristic_fallback",
                        judge_prompt_version="heuristic_v1",
                    )
            else:
                result = None

            if s:
                s.update(metadata={"fallback_used": result is not None})
            return result

    @_bounded_llm_call
    @_lazy_trace_function(stage="llm")
    def call(
        self,
        stage: str,
        response_model: type,
        messages: list[dict[str, str]],
        **kwargs: Any,
    ) -> Any:
        stage_enum = StageName(stage)

        # Get providers from config
        providers = self.config.get_providers_for_stage(stage_enum)

        # Apply hardware profile stage model mapping if available
        if self.hardware_profile:
            stage_models = self.hardware_profile.get_llm_stage_models(stage)
            if stage_models:
                # Filter and reorder providers based on hardware profile priority
                providers = self._apply_hardware_profile_routing(stage, providers, stage_models)

        # Mock mode: return mock result immediately without checking providers
        if self.mock_mode:
            return self._create_mock_result(response_model, stage, **kwargs)

        if not providers:
            raise ValueError(f"No providers configured for stage: {stage}")

        # Build and compress prompt - preserve system message for JSON enforcement
        # Gap A fix: protect critical input sections from truncation (文本/待标注/切句等)
        user_prompt = messages[-1]["content"] if messages else ""
        compressed_prompt, estimated_tokens = self.prompt_compressor.compress(
            user_prompt,
            self._get_schema_json(response_model),
            "",
            protect_markers=PromptCompressor.PROTECT_MARKERS,
        )

        # Rebuild messages with compressed prompt - preserves system message
        messages = self._build_messages(stage_enum, compressed_prompt, "", "")

        # Try each provider in priority order
        last_provider = None
        for provider in providers:
            if last_provider is not None:
                # Log self-healing fallback warning
                logger.warning(f"[WARN] {last_provider.name} 触发限流/错误，正在自愈切换至 {provider.name} 节点...")

            if not self.rate_limiters[provider.name].can_proceed(estimated_tokens):
                logger.warning(f"Rate limit near for {provider.name}, skipping")
                last_provider = provider
                continue

            if self.cost_tracker.is_limit_exceeded(provider.name):
                logger.warning(f"Daily cost limit exceeded for {provider.name}")
                last_provider = provider
                continue

            # Circuit breaker check
            cb = self.circuit_breakers.get(provider.name)
            if cb and not cb.can_proceed():
                logger.warning(f"Circuit breaker open for {provider.name}, skipping")
                last_provider = provider
                continue

            # Health probe check
            if self.health_probe and not self.health_probe.is_healthy(provider.name):
                logger.warning(f"Health probe reports {provider.name} unhealthy, skipping")
                last_provider = provider
                continue

            # Quota registry check before making request
            if not self.quota_registry.can_make_request(provider.name, estimated_tokens):
                logger.warning(f"Quota exceeded for {provider.name}, skipping")
                last_provider = provider
                continue

            # Try direct client first (bypasses LiteLLM for lower latency)
            direct_client = self.get_direct_client(provider)
            client = direct_client if direct_client else self.get_client(provider)
            use_direct = direct_client is not None

            max_retries = 0 if self.mock_mode else 2
            retry_delay = 1.0

            for attempt in range(max_retries + 1):
                try:
                    # Pass full messages list to preserve system message (JSON enforcement)
                    result = client.call(
                        prompt=messages,
                        response_model=response_model,
                        temperature=kwargs.get("temperature", 0.1),
                        max_tokens=kwargs.get("max_tokens", 4000),
                    )

                    # Validate the result matches expected model
                    if result.output is None:
                        logger.warning(f"Provider {provider.name} returned None output for stage {stage}")
                        raise ValueError("LLM returned None output")

                    # Defensive JSON parsing validation
                    # The raw_response should be validated before Pydantic validation.
                    # Only applies to text payloads (str/dict): direct-SDK clients set
                    # raw_response to the SDK object (e.g. ChatCompletion) whose output
                    # instructor already parsed/validated — re-validating it as JSON
                    # wrongly rejects every successful direct-SDK call (2026-09-05,
                    # nvidia_nemotron 全部因此被误判失败).
                    if (
                        hasattr(result, "raw_response")
                        and result.raw_response is not None
                        and isinstance(result.raw_response, (str, dict))
                    ):
                        from .utils import validate_and_parse_llm_response

                        try:
                            validate_and_parse_llm_response(result.raw_response, response_model, stage)
                        except LLMParseError as e:
                            logger.warning(f"Provider {provider.name} returned invalid JSON for stage {stage}: {e}")
                            raise

                    # 缓存命中未触达 provider：不占限流窗口、不计成本，
                    # 否则瞬时缓存命中潮会误触发 "Rate limit near" 级联跳过。
                    if not getattr(result, "from_cache", False):
                        self.rate_limiters[provider.name].record_usage(result.tokens_in + result.tokens_out)
                        self.cost_tracker.add_cost(provider.name, result.cost_usd)

                    # Record success for circuit breaker
                    if cb:
                        cb.record_success()

                    # Track free tier usage
                    if provider.max_daily_cost_usd == 0:
                        self._free_quota_success[provider.name] += 1

                    # Record quota usage
                    self.quota_registry.record_request(
                        provider.name,
                        tokens_used=result.tokens_in + result.tokens_out,
                        success=True,
                    )

                    # Langfuse tracing - lazy import
                    if self._is_langfuse_enabled():
                        try:
                            from ..monitoring.langfuse_client import observe_llm_call

                            observe_llm_call(
                                stage=stage,
                                model=result.model,
                                provider=provider.name,
                                prompt_tokens=result.tokens_in,
                                completion_tokens=result.tokens_out,
                                total_tokens=result.tokens_in + result.tokens_out,
                                cost_usd=result.cost_usd,
                                latency_ms=result.latency_ms,
                                metadata={
                                    "schema_compliance": result.schema_compliance,
                                    "contract_version": result.contract_version,
                                },
                            )
                        except Exception as e:
                            logger.debug(f"Langfuse observe failed: {e}")

                    mode = "direct" if use_direct else "litellm"
                    logger.info(
                        f"LLM call [{stage}] provider={provider.name} mode={mode} "
                        f"model={result.model} tokens={result.tokens_in}/{result.tokens_out} "
                        f"cost=${result.cost_usd:.6f} latency={result.latency_ms}ms "
                        f"schema_ok={result.schema_compliance}"
                    )

                    return result
                except Exception as e:
                    if attempt < max_retries:
                        logger.info(
                            f"Provider {provider.name} attempt {attempt+1}/{max_retries+1} "
                            f"failed for stage {stage}: {e}. Retrying in {retry_delay:.1f}s..."
                        )
                        time.sleep(retry_delay)
                        retry_delay *= 2  # Exponential backoff
                        # Rotate key on retry
                        self.key_pool.record_failure(provider.name)
                        continue
                    else:
                        logger.warning(
                            f"Provider {provider.name} failed all {max_retries+1} attempts " f"for stage {stage}: {e}"
                        )
                        # Record failure for circuit breaker
                        if cb:
                            cb.record_failure()
                        # Record failure for key pool
                        self.key_pool.record_failure(provider.name)
                        # Record failure for free tier tracking
                        if provider.max_daily_cost_usd == 0:
                            self._free_quota_fail[provider.name] += 1
                        # Record quota failure
                        self.quota_registry.record_request(provider.name, tokens_used=0, success=False)
                        break  # Move to next provider

        # All providers failed — Kill Switch heuristic fallback
        # Pass segment_id for judge stage (required)
        # Pass paragraph_index for annotate stage (required for correct paragraph alignment)
        segment_id = "unknown"
        paragraph_index = None
        if stage == "judge":
            # Try to extract segment_id from kwargs
            segment_id = kwargs.get("segment_id", "unknown")
        elif stage == "annotate":
            # Try to extract paragraph_index from kwargs
            paragraph_index = kwargs.get("paragraph_index", 0)
        fallback = self._heuristic_fallback(
            stage, response_model, segment_id=segment_id, paragraph_index=paragraph_index
        )
        if fallback:
            from .client import LLMCallResult

            return LLMCallResult(
                output=fallback,
                model="heuristic_fallback",
                tokens_in=0,
                tokens_out=0,
                cost_usd=0.0,
                latency_ms=0,
                schema_compliance=False,
                raw_response=fallback,
            )

        raise RuntimeError(f"All providers failed for stage {stage}")

    def _create_mock_result(self, response_model, stage: str, **kwargs):
        # Create appropriate mock result based on response_model type
        # Pass kwargs (e.g., segment_id) to mock creation
        if response_model == ParagraphAnnotation:
            mock_output = ParagraphAnnotation(
                paragraph_index=0,
                speaker_canonical_name="旁白",
                is_dialogue=False,
                emotion="neutral",
                emotion_intensity=0.5,
                speech_rate=1.0,
                pitch_shift_semitones=0,
                pause_before_ms=300,
                pause_after_ms=500,
                confidence=0.9,
                difficulty="B",
                needs_sfx=False,
                sfx_tags=[],
                notes="Mock annotation for testing",
            )
        elif response_model == BookAnalysisOutput:
            from ..schemas import BookMeta, CharacterVoiceBinding, EmotionSnapshot

            mock_output = BookAnalysisOutput(
                book_meta=BookMeta(
                    title="Test Book",
                    author="Test Author",
                    genre="小说",
                    difficulty="B",
                    language="zh",
                    era="现代",
                    total_chapters_estimated=10,
                ),
                character_voice_map=[
                    CharacterVoiceBinding(
                        canonical_name="旁白",
                        aliases=[],
                        gender="neutral",
                        age_range="adult",
                        suggested_voice_id="v1",
                        sample_quote="这是一个测试样本。",
                    )
                ],
                emotion_snapshots=[
                    EmotionSnapshot(
                        chapter=1,
                        dominant_emotion="neutral",
                        intensity=0.5,
                        notes="测试情感快照",
                    )
                ],
                story_line_summary="这是一个用于测试的模拟故事主线摘要，包含足够的字符数以满足最小长度要求一百字以上。故事讲述了一个主角在现代都市中经历各种冒险和成长的过程，通过重重困难最终实现自我超越的励志历程，展现了人性的光辉与坚韧。",
                global_style_notes="测试全局文风备注：保持平实叙述风格，对话自然流畅。",
            )
        elif response_model == ExtractionResult:
            mock_output = ExtractionResult(
                raw_text="Test extraction text",
                language="zh",
                page_count=1,
            )
        elif response_model == TtsEditOutput:
            mock_output = TtsEditOutput(
                edited_text="这是模拟编辑后的文本，用于测试。",
                changes_made=["heuristic_fallback_no_llm_available"],
                forbidden_content_removed=[],
                confidence=0.8,
                rationale="LLM unavailable, using heuristic fallback",
            )
        elif response_model == QualityJudgment:
            mock_output = QualityJudgment(
                segment_id=kwargs.get("segment_id", "mock_segment"),
                speaker_clarity=0.8,
                emotion_match=0.8,
                prosody_naturalness=0.8,
                text_audio_alignment=0.8,
                overall_score=0.9,
                issues=[],
                fix_suggestions=[],
                needs_regeneration=False,
                contract_version=1,
                judge_model="mock-model",
                judge_prompt_version="mock_v1",
            )
        elif response_model == FeedbackAnalysis:
            mock_output = FeedbackAnalysis(
                pattern_tags=["dialogue_attribution"],
                semantic_summary="[Mock] LLM 错误标注了对话归属，修正后明确了说话人身份。",
                severity="medium",
                actionable_instruction="标注对话时必须从上下文推断说话人，若引号内无明确主语则检查前文对话。",
                root_cause="prompt 缺少对话归属推断的明确规则",
                confidence=0.85,
            )
        elif response_model == PairwiseJudgment:
            mock_output = PairwiseJudgment(
                segment_id=kwargs.get("segment_id", "mock_segment"),
                winner="tie",
                confidence=0.5,
                dimension_scores={},
                reasoning={},
                overall_reasoning="Mock pairwise judgment for testing",
                judge_model="mock-model",
                judge_prompt_version="mock_v1",
            )
        else:
            # For any other response model, try to create a default instance
            try:
                mock_output = response_model()
            except TypeError:
                # If we can't create an instance, return None to indicate failure
                return None

        from .client import LLMCallResult

        return LLMCallResult(
            output=mock_output,
            model="mock-model",
            tokens_in=10,
            tokens_out=10,
            cost_usd=0.0,
            latency_ms=100,
            schema_compliance=True,
            contract_version=1,
            raw_response=None,
        )

    def get_free_tier_health(self) -> dict[str, Any]:
        """Expose free tier health status for Promotion Gate and monitoring."""
        enabled = self.config.get_all_enabled()
        free_providers = [p for p in enabled if p.max_daily_cost_usd == 0]

        healthy_count = 0
        total_success = 0
        total_fail = 0

        for p in free_providers:
            success = self._free_quota_success.get(p.name, 0)
            fail = self._free_quota_fail.get(p.name, 0)
            total_success += success
            total_fail += fail

            cb = self.circuit_breakers.get(p.name)
            if cb and cb.state == "closed":
                healthy_count += 1
            elif self.health_probe and self.health_probe.is_healthy(p.name):
                healthy_count += 1

        total = total_success + total_fail
        success_rate = total_success / total if total > 0 else 1.0

        # Check local model availability
        local_available = any(p.provider == ProviderType.OLLAMA and p.enabled for p in enabled)

        # Overall health assessment
        if success_rate >= 0.95 and healthy_count >= len(free_providers) * 0.5:
            overall = "green"
        elif success_rate >= 0.8:
            overall = "yellow"
        else:
            overall = "red"

        return {
            "total_free_providers": len(free_providers),
            "healthy_free_providers": healthy_count,
            "free_quota_success_rate": round(success_rate, 4),
            "free_quota_success": total_success,
            "free_quota_fail": total_fail,
            "local_model_available": local_available,
            "overall_health": overall,
            "circuit_breaker_states": {
                name: cb.get_status()
                for name, cb in self.circuit_breakers.items()
                if name in [p.name for p in free_providers]
            },
        }

    def get_quota_status(self, provider_name: str | None = None) -> dict[str, Any]:
        """Get quota registry status for all or a specific provider."""
        if provider_name:
            return self.quota_registry.get_quota_status(provider_name)
        return self.quota_registry.get_all_statuses()

    def get_quota_healthy_providers(self) -> List[str]:
        """Get list of providers with available quota."""
        return self.quota_registry.get_healthy_providers()

    def get_quota_health_score(self, provider_name: str) -> float:
        """Get health score for a provider based on quota availability."""
        return self.quota_registry.get_quota_health_score(provider_name)

    def get_cost_status(self):
        return self.cost_tracker.get_status()

    def get_aggregated_status(self) -> Dict[str, Any]:
        """Get aggregated status of all LLM router components for monitoring endpoint.

        Returns:
            Dict containing:
            - providers: Health status of all providers
            - key_pools: Statistics for all key pools
            - circuit_breakers: State of all circuit breakers
            - cost_tracker: Cost tracking status
            - quota_registry: Quota registry status
            - free_tier_health: Free tier health assessment
            - mock_mode: Whether mock mode is enabled
        """
        # Providers health from health probe
        providers_status = {}
        if self.health_probe:
            all_statuses = self.health_probe.get_all_statuses()
            for name, status in all_statuses.items():
                providers_status[name] = status.to_dict()
        else:
            # Fallback: if no health probe, mark all as healthy
            for provider in self.config.get_all_enabled():
                providers_status[provider.name] = {
                    "provider": provider.name,
                    "is_healthy": True,
                    "latency_ms": 0.0,
                    "last_check": None,
                    "error_message": None,
                    "quota_remaining": None,
                    "quota_limit": None,
                }

        # Key pool stats
        key_pools = self.key_pool.get_all_stats()

        # Circuit breaker states
        circuit_breakers = {}
        for name, cb in self.circuit_breakers.items():
            circuit_breakers[name] = cb.get_status()

        # Cost tracker status
        cost_status = self.cost_tracker.get_status()

        # Quota registry status
        quota_status = self.quota_registry.get_all_statuses()

        # Free tier health
        free_tier_health = self.get_free_tier_health()

        return {
            "providers": providers_status,
            "key_pools": key_pools,
            "circuit_breakers": circuit_breakers,
            "cost_tracker": cost_status,
            "quota_registry": quota_status,
            "free_tier_health": free_tier_health,
            "mock_mode": self.mock_mode,
        }

    @property
    def stage_configs(self) -> Dict[str, StageRoutingConfig]:
        """Backward compatibility: expose stage configs as StageRoutingConfig."""
        configs = {}
        for stage in StageName:
            providers = self.config.get_providers_for_stage(stage)
            if providers:
                configs[stage.value] = StageRoutingConfig(
                    stage=stage.value,
                    models=[
                        ModelConfig(
                            name=p.name,
                            priority=p.priority,
                            enabled=p.enabled,
                            max_daily_cost_usd=p.max_daily_cost_usd,
                            temperature=0.1,
                            max_tokens=4000,
                        )
                        for p in providers
                    ],
                    fallback_model=providers[-1].name if providers else None,
                )
        return configs


def create_router(
    config_path: str = None,
    hardware_profile: Optional[HardwareProfile] = None,
    cost_tracker: Optional[CostTracker] = None,
    quota_registry: Optional[QuotaRegistry] = None,
    mock_mode: bool = False,
) -> LLMRouter:
    return LLMRouter(
        config_path=config_path,
        hardware_profile=hardware_profile,
        cost_tracker=cost_tracker,
        quota_registry=quota_registry,
        mock_mode=mock_mode,
    )


# ── Module-level singleton (S2.1 hot-reload target) ─────────────────────────
#
# A single router instance is shared across the app. The dynamic
# provider-management API mutates the DB provider table and then calls
# :func:`reload_llm_router` to push those changes into the live router without
# restarting the process.

_ROUTER_INSTANCE: Optional["LLMRouter"] = None
_ROUTER_LOCK = threading.Lock()


def get_llm_router(config_path: Optional[str] = None) -> "LLMRouter":
    """Return the process-wide :class:`LLMRouter` singleton (lazily created)."""
    global _ROUTER_INSTANCE
    if _ROUTER_INSTANCE is None:
        with _ROUTER_LOCK:
            if _ROUTER_INSTANCE is None:
                _ROUTER_INSTANCE = create_router(config_path)
    return _ROUTER_INSTANCE


def reload_llm_router(config_path: Optional[str] = None) -> "LLMRouter":
    """Hot-reload the singleton router from its config source.

    Creates the singleton if it does not yet exist, otherwise calls
    :meth:`LLMRouter.reload_config` in place. Safe to call after any provider
    DB mutation; failures are logged but never raised (the DB write already
    succeeded by the time this is invoked).
    """
    global _ROUTER_INSTANCE
    with _ROUTER_LOCK:
        if _ROUTER_INSTANCE is None:
            _ROUTER_INSTANCE = create_router(config_path)
        else:
            try:
                _ROUTER_INSTANCE.reload_config(config_path)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("[LLM Router] reload failed (ignored): %s", exc)
    return _ROUTER_INSTANCE


def reset_llm_router() -> None:
    """Drop the cached singleton (used by tests / app shutdown)."""
    global _ROUTER_INSTANCE
    with _ROUTER_LOCK:
        _ROUTER_INSTANCE = None
