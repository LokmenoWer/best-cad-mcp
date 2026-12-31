"""Read-only inputs and reference decisions for the offline selection experiment."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Observation:
    # Natural logarithms of projected size ratios and a relative center distance.
    residual: float  # log(old box span / current leader's diameter)
    correction: float  # estimated change of scale in log units
    offset: float  # center difference divided by leader diameter
    neighbors: tuple[float, ...]  # log(other concentric diameter / leader diameter)
    verified: bool  # other stations support this size
    missing: bool  # the current profile may be missing an expected size
    error: float  # maximum corrected log span error over both box axes
    rival_error: float  # closest adjusted competing span error
    score: float  # a frozen geometry filter, never an identity probability
    legacy: bool  # the earlier measured method selected this same leader
    allowed: bool  # hard eligibility, including native support and current-scope checks
    passed: bool  # result before the final proximity check in the reference method
    link: str  # member, partial, gap, conflict, or unknown


def baseline(x: Observation) -> bool:
    if not x.allowed or not x.passed:
        return False
    if x.legacy:
        return True
    if x.link not in ("member", "partial"):
        return False
    center = x.residual - 0.5 * x.correction
    return all(abs(center - step) > 0.13 for step in x.neighbors)


def decide(fn, x: Observation) -> bool:
    if not x.allowed:
        return False
    result = fn(x)
    if type(result) is not bool:
        raise TypeError("Return a boolean, never a handle or probability")
    return result
