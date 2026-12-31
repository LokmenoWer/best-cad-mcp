"""AI experiment entry point. Keep this function pure and decide one request at a time."""

from __future__ import annotations

from contracts import Observation, baseline


def recommend(x: Observation) -> bool:
    """Return True to suggest the eligible leader for review or False to abstain.

    Start by replaying the reference. Change this function to test one idea.
    No object identity or permission to write is implied by a recommendation.
    """
    return baseline(x)
