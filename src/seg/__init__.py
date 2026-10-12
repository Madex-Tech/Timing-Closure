"""
SEG — Semantic Execution Graph

Representation layer. Parses raw signoff reports into a versioned,
canonical graph. Does NOT reason about causes — only represents
what the report actually says.

Per GLI-FLOW spec Section 3:
  - Deterministic, no ML
  - Identical inputs → byte-identical graph
  - Versioned, append-only
  - Self-consistency validation gate
"""

from src.seg.graph import (  # noqa: F401
    CanonicalID,
    ConstraintType,
    EdgeType,
    NodeType,
    SEGEdge,
    SEGNode,
    SEGRun,
)
from src.seg.diff import (  # noqa: F401
    DiffEvent,
    DiffEventType,
    SEGDiff,
    compute_diff,
)
from src.seg.builder import (  # noqa: F401
    build_from_vivado_paths,
    build_from_report_file,
)
