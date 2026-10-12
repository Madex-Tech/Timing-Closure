"""
RAG (Retrieval-Augmented Generation) Knowledge Base
Uses TF-IDF vectorization for lightweight embedding + cosine similarity retrieval.
No heavy dependencies (sentence-transformers, faiss) needed.
"""

import json
import logging
import pickle
import re
from pathlib import Path
from typing import Optional

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from .scraper import OptimizationPattern, VLSIKnowledgeScraper

logger = logging.getLogger(__name__)


class VLSIKnowledgeBase:
    """
    TF-IDF based retrieval over VLSI optimization patterns.
    Retrieves relevant optimization techniques based on:
    - Critical path characteristics (cell types, depth, fanout)
    - Timing violation severity
    - Design features
    """

    def __init__(self, cache_dir: Path = None):
        self.cache_dir = Path(cache_dir) if cache_dir else Path("gli_flow_runs/.knowledge_cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.vectorizer: Optional[TfidfVectorizer] = None
        self.tfidf_matrix = None
        self.patterns: list[OptimizationPattern] = []
        self._loaded = False

    def _pattern_to_text(self, p: OptimizationPattern) -> str:
        """Convert a pattern to a searchable text document."""
        parts = [
            p.title,
            p.category,
            p.subcategory,
            p.description,
            p.technique,
            p.applicability,
            ' '.join(p.tags),
            ' '.join(p.path_features),
        ]
        return ' '.join(part for part in parts if part)

    def build(self, patterns: list[OptimizationPattern] = None):
        """Build the TF-IDF index from patterns."""
        if patterns is None:
            scraper = VLSIKnowledgeScraper(self.cache_dir)
            patterns = scraper.get_patterns()

        self.patterns = patterns
        if not patterns:
            logger.warning("No patterns to index")
            return

        # Build TF-IDF matrix
        documents = [self._pattern_to_text(p) for p in patterns]
        self.vectorizer = TfidfVectorizer(
            max_features=5000,
            ngram_range=(1, 2),
            stop_words='english',
            sublinear_tf=True,
        )
        self.tfidf_matrix = self.vectorizer.fit_transform(documents)
        self._loaded = True

        # Save to cache
        self._save()
        logger.info(f"Knowledge base built: {len(patterns)} patterns, "
                     f"{self.tfidf_matrix.shape[1]} features")

    def _save(self):
        """Persist the index to disk."""
        if not self._loaded:
            return
        cache = self.cache_dir / "rag_index.pkl"
        data = {
            "vectorizer": self.vectorizer,
            "matrix": self.tfidf_matrix,
            "patterns": [p.__dict__ for p in self.patterns],
        }
        with open(cache, 'wb') as f:
            pickle.dump(data, f)

    def load(self) -> bool:
        """Load cached index."""
        cache = self.cache_dir / "rag_index.pkl"
        if not cache.exists():
            return False
        try:
            with open(cache, 'rb') as f:
                data = pickle.load(f)
            self.vectorizer = data["vectorizer"]
            self.tfidf_matrix = data["matrix"]
            self.patterns = [OptimizationPattern(**d) for d in data["patterns"]]
            self._loaded = True
            return True
        except Exception as e:
            logger.warning(f"Failed to load RAG cache: {e}")
            return False

    def ensure_loaded(self):
        """Load or build the index."""
        if self._loaded:
            return
        if not self.load():
            self.build()

    def _extract_path_features(self, timing_report: str) -> dict:
        """Extract features from an OpenROAD timing report."""
        features = {
            "has_carry_chain": False,
            "has_mux_chain": False,
            "has_buffer_chain": False,
            "has_adder": False,
            "logic_depth": 0,
            "path_delay_ns": 0.0,
            "slack_ns": 0.0,
            "cell_types": [],
            "critical_module": "",
        }

        lines = timing_report.split('\n')
        cell_types = set()
        depth = 0

        for line in lines:
            lower = line.lower()
            # Count logic stages
            if ('/' in line and ('sky130' in lower or 'x (' in lower.replace('  ', ' '))):
                depth += 1

            # Detect carry chains
            if 'cout' in lower or '_fa_' in lower or '_ha_' in lower:
                features["has_carry_chain"] = True
                features["has_adder"] = True

            # Detect MUX chains
            if 'mux' in lower:
                features["has_mux_chain"] = True

            # Detect buffer chains
            if 'buf_' in lower and 'place' in lower:
                features["has_buffer_chain"] = True

            # Extract cell types
            m = re.search(r'\(sky130_fd_sc_hd__(\w+)', line)
            if m:
                cell_types.add(m.group(1))

            # Extract slack
            m = re.search(r'([-\d.]+)\s+slack\s+\((MET|VIOLATED)\)', line)
            if m:
                features["slack_ns"] = float(m.group(1))

            # Extract path delay
            m = re.search(r'(\d+\.\d+)\s+data arrival time', line)
            if m:
                features["path_delay_ns"] = float(m.group(1))

            # Extract critical module
            m = re.search(r'Endpoint:\s+(\w+)', line)
            if m:
                features["critical_module"] = m.group(1)

        features["logic_depth"] = depth
        features["cell_types"] = list(cell_types)
        return features

    def query(self, timing_report: str, top_k: int = 5) -> list[tuple[OptimizationPattern, float]]:
        """
        Query the knowledge base with a timing report.
        Returns top-K relevant patterns with similarity scores.
        """
        self.ensure_loaded()
        if not self._loaded or self.tfidf_matrix is None:
            return [(p, 1.0) for p in self.patterns[:top_k]]

        # Build query from timing report features
        features = self._extract_path_features(timing_report)
        query_parts = []

        # Add feature-based keywords
        if features["has_carry_chain"]:
            query_parts.extend(["carry chain", "adder optimization", "carry select", "arithmetic"])
        if features["has_mux_chain"]:
            query_parts.extend(["mux optimization", "multiplexer", "decoder", "priority"])
        if features["has_buffer_chain"]:
            query_parts.extend(["fanout", "buffer", "register replication", "high fanout"])
        if features["has_adder"]:
            query_parts.extend(["adder", "carry", "arithmetic", "datapath"])
        if features["logic_depth"] > 15:
            query_parts.extend(["pipelining", "pipeline register", "deep logic", "retiming"])
        if features["slack_ns"] < 0 and features["slack_ns"] > -0.5:
            query_parts.extend(["near closure", "cell sizing", "slack margin", "tight timing"])
        if features["slack_ns"] < -1.0:
            query_parts.extend(["pipeline", "restructure", "major optimization", "critical path"])

        # Also add the raw timing report text
        query_parts.append(timing_report[:500])

        query_text = ' '.join(query_parts)
        query_vec = self.vectorizer.transform([query_text])

        # Compute similarities
        similarities = cosine_similarity(query_vec, self.tfidf_matrix).flatten()

        # Boost scores based on feature matching
        for idx, pattern in enumerate(self.patterns):
            boost = 0.0
            if features["has_carry_chain"] and "carry" in ' '.join(pattern.path_features):
                boost += 0.3
            if features["has_mux_chain"] and "mux" in ' '.join(pattern.path_features):
                boost += 0.3
            if features["has_buffer_chain"] and "fanout" in ' '.join(pattern.path_features):
                boost += 0.3
            if features["logic_depth"] > 15 and "deep_logic" in pattern.path_features:
                boost += 0.3
            similarities[idx] = min(1.0, similarities[idx] + boost)

        # Get top-K
        top_indices = np.argsort(similarities)[::-1][:top_k]
        results = [(self.patterns[i], float(similarities[i])) for i in top_indices]
        return results

    def format_for_llm(self, timing_report: str, top_k: int = 4) -> str:
        """
        Query the KB and format results as context for the LLM prompt.
        """
        results = self.query(timing_report, top_k=top_k)
        if not results:
            return ""

        features = self._extract_path_features(timing_report)

        lines = [
            "OPTIMIZATION KNOWLEDGE BASE — Relevant techniques for this critical path:",
            f"  Path features: depth={features['logic_depth']}, "
            f"delay={features['path_delay_ns']:.2f}ns, "
            f"slack={features['slack_ns']:.2f}ns, "
            f"carry={features['has_carry_chain']}, "
            f"mux={features['has_mux_chain']}, "
            f"buffer={features['has_buffer_chain']}",
            "",
        ]

        for i, (pattern, score) in enumerate(results):
            lines.append(f"  [{i+1}] {pattern.title} (relevance: {score:.2f})")
            lines.append(f"      Category: {pattern.category}/{pattern.subcategory}")
            if pattern.technique:
                tech = pattern.technique[:300]
                lines.append(f"      Technique: {tech}")
            if pattern.code_before:
                lines.append(f"      Before: {pattern.code_before[:150]}")
            if pattern.code_after:
                lines.append(f"      After: {pattern.code_after[:150]}")
            if pattern.applicability:
                lines.append(f"      When: {pattern.applicability}")
            lines.append("")

        return '\n'.join(lines)
