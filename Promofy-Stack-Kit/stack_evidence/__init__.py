"""Local, passive attribution of public integration components."""

from .catalogue import PublicGames
from .detector import analyze

__all__ = ["PublicGames", "analyze"]
