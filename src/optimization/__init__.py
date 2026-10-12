"""
Optimization Engine — LLM-powered, CCR-grounded.

The LLM receives CCR's deterministic diagnosis (ranked causes with
evidence trails), NOT raw timing reports. It proposes fixes that are
traceable back to scored causal edges.

Architecture:
  SEG → CCR → [scored diagnosis] → LLM optimization → fix proposals
"""
