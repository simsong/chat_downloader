from dataclasses import dataclass


@dataclass(frozen=True)
class ModelPricing:
    model_name: str
    input_usd_per_million_tokens: float
    output_usd_per_million_tokens: float


@dataclass(frozen=True)
class UsageCostEstimate:
    model_name: str
    input_cost_usd: float
    output_cost_usd: float
    total_cost_usd: float


DEFAULT_PRICING = {
    "gemini-3-flash-preview": ModelPricing(
        model_name="gemini-3-flash-preview",
        input_usd_per_million_tokens=0.50,
        output_usd_per_million_tokens=3.00,
    ),
    "gemini-3.1-flash-lite-preview": ModelPricing(
        model_name="gemini-3.1-flash-lite-preview",
        input_usd_per_million_tokens=0.25,
        output_usd_per_million_tokens=1.50,
    ),
    "gemini-3.1-pro-preview": ModelPricing(
        model_name="gemini-3.1-pro-preview",
        input_usd_per_million_tokens=2.00,
        output_usd_per_million_tokens=12.00,
    ),
    "gemini-2.5-flash": ModelPricing(
        model_name="gemini-2.5-flash",
        input_usd_per_million_tokens=0.30,
        output_usd_per_million_tokens=2.50,
    ),
}


def get_model_pricing(model_name: str) -> ModelPricing:
    if model_name in DEFAULT_PRICING:
        return DEFAULT_PRICING[model_name]

    for prefix, pricing in DEFAULT_PRICING.items():
        if model_name.startswith(prefix):
            return pricing

    return ModelPricing(
        model_name=model_name,
        input_usd_per_million_tokens=0.0,
        output_usd_per_million_tokens=0.0,
    )


def estimate_usage_cost(
    model_name: str,
    *,
    prompt_tokens: int,
    candidate_tokens: int = 0,
) -> UsageCostEstimate:
    pricing = get_model_pricing(model_name)
    input_cost_usd = (prompt_tokens / 1_000_000) * pricing.input_usd_per_million_tokens
    output_cost_usd = (candidate_tokens / 1_000_000) * pricing.output_usd_per_million_tokens
    return UsageCostEstimate(
        model_name=pricing.model_name,
        input_cost_usd=input_cost_usd,
        output_cost_usd=output_cost_usd,
        total_cost_usd=input_cost_usd + output_cost_usd,
    )
