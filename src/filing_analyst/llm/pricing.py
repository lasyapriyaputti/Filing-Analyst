"""Token pricing loader and exact Decimal cost calculation."""

from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

_ONE_MILLION = Decimal("1000000")
_USD_QUANT = Decimal("0.000001")
_DEFAULT_PRICING_PATH = Path(__file__).resolve().parents[3] / "config" / "pricing.yaml"


class ModelPrice(BaseModel):
    """Per-million-token USD pricing for a single model."""

    input_per_mtok: Decimal = Field(ge=Decimal("0"))
    output_per_mtok: Decimal = Field(ge=Decimal("0"))
    cache_read_per_mtok: Decimal | None = Field(default=None, ge=Decimal("0"))
    cache_creation_per_mtok: Decimal | None = Field(default=None, ge=Decimal("0"))


class PricingTable:
    """Lookup table for model token rates; returns None when pricing is unknown."""

    def __init__(self, models: dict[str, ModelPrice] | None = None) -> None:
        self._models: dict[str, ModelPrice] = dict(models or {})

    def get_price(self, model: str) -> ModelPrice | None:
        """Return pricing for ``model``, or None if not configured."""
        return self._models.get(model)

    def compute_cost_usd(
        self,
        model: str,
        input_tokens: int | None,
        output_tokens: int | None,
        *,
        cache_read_input_tokens: int = 0,
        cache_creation_input_tokens: int = 0,
    ) -> Decimal | None:
        """Calculate exact USD cost quantized to 6 decimal places, or None if unknown."""
        if input_tokens is None or output_tokens is None:
            return None
        price = self.get_price(model)
        if price is None:
            return None

        total = (
            Decimal(input_tokens) * price.input_per_mtok
            + Decimal(output_tokens) * price.output_per_mtok
        )
        if cache_read_input_tokens > 0 and price.cache_read_per_mtok is not None:
            total += Decimal(cache_read_input_tokens) * price.cache_read_per_mtok
        if cache_creation_input_tokens > 0 and price.cache_creation_per_mtok is not None:
            total += Decimal(cache_creation_input_tokens) * price.cache_creation_per_mtok

        return (total / _ONE_MILLION).quantize(_USD_QUANT, rounding=ROUND_HALF_UP)


def load_pricing(path: Path | None = None) -> PricingTable:
    """Load model pricing from YAML; returns an empty table if the file is absent."""
    target = path if path is not None else _DEFAULT_PRICING_PATH
    if not target.exists():
        return PricingTable()

    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return PricingTable()

    raw_models = raw.get("models")
    if not isinstance(raw_models, dict):
        return PricingTable()

    parsed: dict[str, ModelPrice] = {}
    for model_id, entry in raw_models.items():
        if isinstance(model_id, str) and isinstance(entry, dict):
            parsed[model_id] = ModelPrice.model_validate(entry)
    return PricingTable(parsed)
