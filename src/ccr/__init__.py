"""
CCR — Constraint Causality Resolver

Deterministic root-cause attribution engine. Zero ML.

Per GLI-FLOW spec Section 4:
  1. Graph diff (from SEG)
  2. Candidate enumeration
  3. 4-component scoring (proximity, magnitude, breadth, precedent)
  4. Ranked causal edges with evidence trails
"""

from src.ccr.resolver import (  # noqa: F401
    CausalEdge,
    CCRResult,
    resolve,
)
