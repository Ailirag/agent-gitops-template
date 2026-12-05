"""Model cost metering and per-run / daily budget enforcement."""

from __future__ import annotations

from dataclasses import dataclass

from .schema import LLMSpec


@dataclass(frozen=True)
class ModelRate:
    input_per_million_usd: float
    output_per_million_usd: float


# Default USD/1M token rates for common GT models (overridable in agent.yaml llm.*_price_per_million)
DEFAULT_MODEL_RATES: list[tuple[str, ModelRate]] = [
    ("deepseek-v4.1-flash", ModelRate(2.459016, 4.098360)),  # Yandex AI Studio metered rate
    ("deepseek-chat", ModelRate(0.27, 1.10)),
    ("deepseek-reasoner", ModelRate(0.55, 2.19)),
    ("deepseek", ModelRate(0.50, 2.00)),
    ("qwen", ModelRate(0.40, 1.20)),
    ("alice", ModelRate(0.30, 0.90)),
    ("opus", ModelRate(15.00, 75.00)),
    ("sonnet", ModelRate(3.00, 15.00)),
    ("haiku", ModelRate(0.80, 4.00)),
    ("glm", ModelRate(0.50, 1.50)),
]

FALLBACK_RATE = ModelRate(1.00, 3.00)


class BudgetExceededError(RuntimeError):
    """Raised when a run or daily cost ceiling is exceeded."""


def resolve_model_rate(llm: LLMSpec) -> ModelRate:
    if llm.input_price_per_million is not None and llm.output_price_per_million is not None:
        return ModelRate(llm.input_price_per_million, llm.output_price_per_million)

    model_lc = llm.model.lower()
    matched = FALLBACK_RATE
    for substr, rate in DEFAULT_MODEL_RATES:
        if substr in model_lc:
            matched = rate
            break

    return ModelRate(
        input_per_million_usd=(
            llm.input_price_per_million
            if llm.input_price_per_million is not None
            else matched.input_per_million_usd
        ),
        output_per_million_usd=(
            llm.output_price_per_million
            if llm.output_price_per_million is not None
            else matched.output_per_million_usd
        ),
    )


def compute_cost_usd(llm: LLMSpec, input_tokens: int, output_tokens: int) -> float:
    rate = resolve_model_rate(llm)
    cost = (max(0, input_tokens) / 1_000_000.0) * rate.input_per_million_usd + (
        max(0, output_tokens) / 1_000_000.0
    ) * rate.output_per_million_usd
    return round(cost, 6)


def check_daily_budget(llm: LLMSpec, spent_today_usd: float) -> None:
    if spent_today_usd >= llm.limits.max_daily_cost_usd:
        raise BudgetExceededError(
            f"Daily budget limit reached: spent ${spent_today_usd:.4f} >= "
            f"max_daily_cost_usd ${llm.limits.max_daily_cost_usd:.2f}"
        )


def check_run_budget(llm: LLMSpec, run_cost_usd: float) -> None:
    if run_cost_usd > llm.limits.max_cost_usd:
        raise BudgetExceededError(
            f"Run cost ${run_cost_usd:.4f} exceeded max_cost_usd ${llm.limits.max_cost_usd:.2f}"
        )
