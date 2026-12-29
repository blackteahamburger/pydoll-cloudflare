"""Checked navigation on caller-owned PyDoll tabs."""

from ._core import ChallengeTimeout, NavigationResult
from ._navigate import navigate

__all__ = ["ChallengeTimeout", "NavigationResult", "navigate"]
