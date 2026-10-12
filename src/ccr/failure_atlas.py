"""
Failure Atlas — persistent pattern memory for CCR.

Append-only store of confirmed failure patterns.
Human-confirmation gated: patterns are only promoted to
"confirmed" status after explicit validation.

Per-project scoped. Serialized as JSON for portability.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class AtlasEntry:
    """A single pattern in the Failure Atlas."""
    fingerprint: str                    # DiffEvent fingerprint
    description: str                    # Human-readable description
    occurrences: int = 1               # How many times this pattern was seen
    confidence: float = 0.5            # 0.0 to 1.0 (1.0 = human-confirmed)
    confirmed: bool = False            # Has a human validated this?
    first_seen: str = ""               # ISO timestamp
    last_seen: str = ""                # ISO timestamp
    project: str = ""                  # Project scope
    tags: list[str] = field(default_factory=list)

    # What fix worked (if known)
    recommended_action: str = ""
    action_success_rate: float = 0.0

    # Context
    example_paths: list[str] = field(default_factory=list)  # Sample affected paths
    example_evidence: list[str] = field(default_factory=list)  # Sample evidence lines


class FailureAtlas:
    """
    Persistent pattern memory.

    Provides `lookup()` for CCR's precedent scoring and
    `record()` for learning from new runs.
    """

    def __init__(self, project: str = "default", store_path: str | None = None):
        self.project = project
        self.store_path = Path(store_path) if store_path else None
        self._entries: dict[str, AtlasEntry] = {}
        self._dirty = False

        if self.store_path and self.store_path.exists():
            self._load()

    def lookup(self, fingerprint: str) -> AtlasEntry | None:
        """Look up a pattern by fingerprint. Returns None if unknown."""
        return self._entries.get(fingerprint)

    def record(
        self,
        fingerprint: str,
        description: str,
        affected_paths: list[str] | None = None,
        evidence: list[str] | None = None,
    ) -> AtlasEntry:
        """
        Record a pattern observation. Increments count if already known.
        Does NOT auto-confirm — confirmation requires explicit human action.
        """
        now = datetime.now(timezone.utc).isoformat()

        if fingerprint in self._entries:
            entry = self._entries[fingerprint]
            entry.occurrences += 1
            entry.last_seen = now
            if affected_paths:
                # Keep up to 5 example paths
                for p in affected_paths:
                    if p not in entry.example_paths:
                        entry.example_paths.append(p)
                entry.example_paths = entry.example_paths[:5]
            if evidence:
                for e in evidence:
                    if e not in entry.example_evidence:
                        entry.example_evidence.append(e)
                entry.example_evidence = entry.example_evidence[:10]
        else:
            entry = AtlasEntry(
                fingerprint=fingerprint,
                description=description,
                occurrences=1,
                first_seen=now,
                last_seen=now,
                project=self.project,
                example_paths=affected_paths[:5] if affected_paths else [],
                example_evidence=evidence[:10] if evidence else [],
            )
            self._entries[fingerprint] = entry

        self._dirty = True
        return entry

    def confirm(self, fingerprint: str, recommended_action: str = "") -> bool:
        """
        Human-confirm a pattern. Boosts confidence to 1.0.
        Returns False if fingerprint not found.
        """
        entry = self._entries.get(fingerprint)
        if not entry:
            return False

        entry.confirmed = True
        entry.confidence = 1.0
        if recommended_action:
            entry.recommended_action = recommended_action
        self._dirty = True
        return True

    def get_all_entries(self) -> list[AtlasEntry]:
        """Get all entries, sorted by occurrence count."""
        return sorted(self._entries.values(),
                      key=lambda e: e.occurrences, reverse=True)

    def get_confirmed(self) -> list[AtlasEntry]:
        """Get only human-confirmed entries."""
        return [e for e in self._entries.values() if e.confirmed]

    def save(self) -> None:
        """Persist to disk."""
        if not self.store_path:
            logger.warning("FailureAtlas: no store_path configured, cannot save")
            return

        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "project": self.project,
            "entries": {k: asdict(v) for k, v in self._entries.items()},
        }
        with open(self.store_path, "w") as f:
            json.dump(data, f, indent=2)

        self._dirty = False
        logger.info(f"FailureAtlas: saved {len(self._entries)} entries to {self.store_path}")

    def _load(self) -> None:
        """Load from disk."""
        try:
            with open(self.store_path) as f:  # type: ignore
                data = json.load(f)

            self.project = data.get("project", self.project)
            for key, entry_dict in data.get("entries", {}).items():
                self._entries[key] = AtlasEntry(**entry_dict)

            logger.info(f"FailureAtlas: loaded {len(self._entries)} entries")
        except Exception as e:
            logger.warning(f"FailureAtlas: failed to load from {self.store_path}: {e}")

    def __len__(self) -> int:
        return len(self._entries)

    def summary(self) -> str:
        """Brief summary for logging/display."""
        confirmed = sum(1 for e in self._entries.values() if e.confirmed)
        return (
            f"FailureAtlas[{self.project}]: "
            f"{len(self._entries)} patterns, {confirmed} confirmed"
        )
