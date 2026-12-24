"""Regulatory source adapters for official iGaming licence registers."""
from .base import SCHEMA, REGULATORY_ANALYZER_SCHEMA, normalize_domain
from .sources import (
    AnjouanAdapter,
    CuracaoAdapter,
    EstoniaAdapter,
    MGAAdapter,
    UKGCAdapter,
    get_adapters,
)
from .routing import (
    OFFICIAL_SOURCES,
    STATUS_VOCABULARY,
    adapter_for_jurisdiction,
    build_regulatory_plan,
    reconcile_regulatory_claims,
    source_authenticity,
)

__all__ = [
    "SCHEMA",
    "REGULATORY_ANALYZER_SCHEMA",
    "normalize_domain",
    "UKGCAdapter",
    "MGAAdapter",
    "CuracaoAdapter",
    "AnjouanAdapter",
    "EstoniaAdapter",
    "get_adapters",
    "OFFICIAL_SOURCES",
    "STATUS_VOCABULARY",
    "adapter_for_jurisdiction",
    "build_regulatory_plan",
    "reconcile_regulatory_claims",
    "source_authenticity",
]
