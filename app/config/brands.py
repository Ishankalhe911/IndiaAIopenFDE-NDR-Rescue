from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from app.settings import get_settings


class BrandPolicy(BaseModel):
    brand_key: str = "default"
    display_name: str = "Dellivery Partner Brand"
    tone: str = "polite, clear, and concise"
    default_language: str = "en"
    supported_languages: list[str] = Field(
        default_factory=lambda: ["en", "hinglish", "hi", "ta"]
    )
    allowed_actions: list[str] = Field(
        default_factory=lambda: ["reattempt", "address_update", "prepaid", "rto", "opt_out"]
    )
    allow_neighbor_delivery: bool = True
    max_reattempt_days: int = 3
    prioritize_prepaid_nudge: bool = True
    ops_contact: str = "Dellivery Support at 1800-120-DELV or help@dellivery.example"
    brand_signature: str = "Dellivery Delivery Support"

    def is_action_allowed(self, action: str) -> bool:
        return action.strip().lower() in {a.lower() for a in self.allowed_actions}


class BrandRegistry:
    def __init__(self, default_policy: BrandPolicy, brands: dict[str, BrandPolicy]) -> None:
        self.default_policy = default_policy
        self._brands = brands
        self._by_lower = {k.strip().lower(): v for k, v in brands.items()}

    def get(self, brand_name: str | None) -> BrandPolicy:
        if not brand_name:
            return self.default_policy
        key = brand_name.strip().lower()
        if key in self._by_lower:
            return self._by_lower[key]
        return self.default_policy.model_copy(
            update={
                "brand_key": brand_name.strip(),
                "display_name": brand_name.strip(),
                "brand_signature": f"Dellivery Delivery Team for {brand_name.strip()}",
            }
        )

    def all_brands(self) -> dict[str, BrandPolicy]:
        return dict(self._brands)


def _merge_policy(default_raw: dict[str, Any], brand_key: str, override: dict[str, Any]) -> BrandPolicy:
    merged = {**default_raw, **override, "brand_key": brand_key}
    return BrandPolicy.model_validate(merged)


@lru_cache(maxsize=1)
def load_brand_registry(config_path: str | None = None) -> BrandRegistry:
    path = Path(config_path or get_settings().brands_config_path)
    if not path.exists():
        return BrandRegistry(default_policy=BrandPolicy(), brands={})

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    default_raw: dict[str, Any] = raw.get("default") or {}
    default_policy = BrandPolicy.model_validate({**default_raw, "brand_key": "default"})

    brands: dict[str, BrandPolicy] = {}
    for name, cfg in (raw.get("brands") or {}).items():
        brands[name] = _merge_policy(default_raw, name, cfg or {})

    return BrandRegistry(default_policy=default_policy, brands=brands)


def get_brand_policy(brand_name: str | None) -> BrandPolicy:
    return load_brand_registry().get(brand_name)


def load_brands() -> dict[str, BrandPolicy]:
    return load_brand_registry().all_brands()
