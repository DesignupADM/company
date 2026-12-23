"""Shared interface for all Intelligence analyzers.

Every analyzer must implement:
    analyze(raw_dir: Path) -> dict
"""
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict


class BaseAnalyzer(ABC):
    """Abstract base class for Intelligence analyzers."""

    @abstractmethod
    def analyze(self, raw_dir: Path) -> Dict[str, Any]:
        """Run analysis on the raw artifacts directory.

        Args:
            raw_dir: Path to data/<domain>/raw/ containing Scrapy/HAR/DNS outputs.

        Returns:
            A dictionary of analysis results keyed by analyzer name.
        """
        raise NotImplementedError(
            f"{self.__class__.__name__}.analyze() must be implemented by subclasses"
        )

    def run(self, raw_dir: Path) -> Dict[str, Any]:
        """Convenience alias for analyze()."""
        return self.analyze(raw_dir)
