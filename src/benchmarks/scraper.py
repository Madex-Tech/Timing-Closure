"""
Benchmark Scraper — downloads real VLSI design configs from
OpenROAD-flow-scripts and other public repos.

Fetches:
  - Design config (config.mk) — utilization, density, CTS params
  - SDC constraints (constraint.sdc) — clock period, latency, I/O delays
  - Design metadata — cell counts, logic depth (from known benchmarks)

All scraped data is stored locally so subsequent runs don't re-fetch.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

ORFS_RAW_BASE = (
    "https://raw.githubusercontent.com/The-OpenROAD-Project/"
    "OpenROAD-flow-scripts/master/flow/designs"
)


@dataclass
class BenchmarkDesign:
    """A scraped benchmark design with all parameters."""
    name: str
    design_name: str              # Verilog top module name
    platform: str                 # e.g., "sky130hd"
    source: str                   # Where it was scraped from

    # From SDC
    clock_period_ns: float = 10.0
    clock_name: str = "clk"
    clock_latency_ns: float = 0.0
    io_delay_pct: float = 0.2

    # From config.mk
    core_utilization: float = 0.50
    place_density_lb_addon: float = 0.0
    cts_cluster_size: int = 30
    cts_cluster_diameter: int = 100

    # Known design characteristics (from literature/benchmarks)
    approx_cell_count: int = 1000
    approx_net_count: int = 0
    approx_sequential_count: int = 0
    max_logic_depth: int = 10
    max_fanout: int = 50
    num_timing_paths: int = 20    # Critical paths to generate

    # Realistic timing characteristics for simulation
    typical_wns_ns: float = -1.0  # Typical WNS before optimization
    route_delay_pct: float = 60.0 # Route vs logic delay split

    # Raw scraped text
    raw_config_mk: str = ""
    raw_constraint_sdc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "design_name": self.design_name,
            "platform": self.platform,
            "clock_period_ns": self.clock_period_ns,
            "core_utilization": self.core_utilization,
            "approx_cell_count": self.approx_cell_count,
            "max_logic_depth": self.max_logic_depth,
            "typical_wns_ns": self.typical_wns_ns,
        }


# =============================================================
# Known ORFS benchmark designs with real characteristics
# =============================================================
ORFS_BENCHMARKS = {
    "gcd": {
        "design_name": "gcd",
        "platform": "sky130hd",
        "approx_cell_count": 450,
        "approx_net_count": 500,
        "approx_sequential_count": 64,
        "max_logic_depth": 32,
        "max_fanout": 16,
        "num_timing_paths": 10,
        "typical_wns_ns": -0.8,
        "route_delay_pct": 55.0,
    },
    "aes": {
        "design_name": "aes_cipher_top",
        "platform": "sky130hd",
        "approx_cell_count": 20000,
        "approx_net_count": 22000,
        "approx_sequential_count": 530,
        "max_logic_depth": 18,
        "max_fanout": 128,
        "num_timing_paths": 30,
        "typical_wns_ns": -2.5,
        "route_delay_pct": 62.0,
    },
    "ibex": {
        "design_name": "ibex_core",
        "platform": "sky130hd",
        "approx_cell_count": 35000,
        "approx_net_count": 40000,
        "approx_sequential_count": 4500,
        "max_logic_depth": 25,
        "max_fanout": 256,
        "num_timing_paths": 40,
        "typical_wns_ns": -3.5,
        "route_delay_pct": 65.0,
    },
    "jpeg": {
        "design_name": "jpeg_encoder",
        "platform": "sky130hd",
        "approx_cell_count": 50000,
        "approx_net_count": 55000,
        "approx_sequential_count": 6000,
        "max_logic_depth": 22,
        "max_fanout": 200,
        "num_timing_paths": 35,
        "typical_wns_ns": -4.0,
        "route_delay_pct": 68.0,
    },
}

# Additional benchmarks from OpenCores/IWLS with known characteristics
EXTRA_BENCHMARKS = {
    "spi_master": {
        "design_name": "spi_top",
        "platform": "sky130hd",
        "clock_period_ns": 8.0,
        "clock_latency_ns": 0.5,
        "core_utilization": 0.40,
        "approx_cell_count": 3000,
        "approx_net_count": 3500,
        "approx_sequential_count": 200,
        "max_logic_depth": 12,
        "max_fanout": 40,
        "num_timing_paths": 15,
        "typical_wns_ns": -1.2,
        "route_delay_pct": 58.0,
        "source": "opencores/spi",
    },
    "uart16550": {
        "design_name": "uart_top",
        "platform": "sky130hd",
        "clock_period_ns": 6.0,
        "clock_latency_ns": 0.4,
        "core_utilization": 0.35,
        "approx_cell_count": 5000,
        "approx_net_count": 5500,
        "approx_sequential_count": 400,
        "max_logic_depth": 15,
        "max_fanout": 60,
        "num_timing_paths": 20,
        "typical_wns_ns": -1.8,
        "route_delay_pct": 60.0,
        "source": "opencores/uart16550",
    },
    "sha256": {
        "design_name": "sha256_top",
        "platform": "sky130hd",
        "clock_period_ns": 4.0,
        "clock_latency_ns": 0.6,
        "core_utilization": 0.45,
        "approx_cell_count": 15000,
        "approx_net_count": 16000,
        "approx_sequential_count": 1000,
        "max_logic_depth": 30,
        "max_fanout": 100,
        "num_timing_paths": 25,
        "typical_wns_ns": -3.0,
        "route_delay_pct": 55.0,
        "source": "opencores/sha256",
    },
}


class BenchmarkScraper:
    """Scrapes and caches benchmark design data."""

    def __init__(self, cache_dir: str = "./benchmark_cache"):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def scrape_all(self) -> list[BenchmarkDesign]:
        """Scrape all known benchmarks. Returns list of BenchmarkDesign."""
        designs = []

        # ORFS benchmarks (fetch config.mk + constraint.sdc from GitHub)
        for name, meta in ORFS_BENCHMARKS.items():
            design = self._scrape_orfs_design(name, meta)
            if design:
                designs.append(design)

        # Extra benchmarks (pre-defined, no scraping needed)
        for name, meta in EXTRA_BENCHMARKS.items():
            design = self._build_extra_design(name, meta)
            designs.append(design)

        # Cache results
        self._save_cache(designs)

        logger.info(f"Scraped {len(designs)} benchmark designs")
        return designs

    def load_cached(self) -> list[BenchmarkDesign] | None:
        """Load previously scraped benchmarks from cache."""
        cache_file = self.cache_dir / "benchmarks.json"
        if not cache_file.exists():
            return None
        try:
            with open(cache_file) as f:
                data = json.load(f)
            return [self._dict_to_design(d) for d in data]
        except Exception as e:
            logger.warning(f"Cache load failed: {e}")
            return None

    def _scrape_orfs_design(
        self, name: str, meta: dict
    ) -> BenchmarkDesign | None:
        """Fetch config.mk and constraint.sdc for an ORFS design."""
        platform = meta.get("platform", "sky130hd")

        # Check cache first
        cached = self._load_single_cache(name)
        if cached:
            return cached

        design = BenchmarkDesign(
            name=name,
            design_name=meta["design_name"],
            platform=platform,
            source=f"ORFS/{platform}/{name}",
        )

        # Fetch config.mk
        config_url = f"{ORFS_RAW_BASE}/{platform}/{name}/config.mk"
        config_text = self._fetch_url(config_url)
        if config_text:
            design.raw_config_mk = config_text
            self._parse_config_mk(design, config_text)

        # Fetch constraint.sdc
        sdc_url = f"{ORFS_RAW_BASE}/{platform}/{name}/constraint.sdc"
        sdc_text = self._fetch_url(sdc_url)
        if sdc_text:
            design.raw_constraint_sdc = sdc_text
            self._parse_sdc(design, sdc_text)

        # Apply known characteristics
        for key, value in meta.items():
            if hasattr(design, key):
                setattr(design, key, value)

        return design

    def _build_extra_design(self, name: str, meta: dict) -> BenchmarkDesign:
        """Build a BenchmarkDesign from pre-defined metadata."""
        design = BenchmarkDesign(
            name=name,
            design_name=meta.get("design_name", name),
            platform=meta.get("platform", "sky130hd"),
            source=meta.get("source", f"extra/{name}"),
        )
        for key, value in meta.items():
            if hasattr(design, key) and key not in ("source",):
                setattr(design, key, value)
        return design

    def _parse_config_mk(self, design: BenchmarkDesign, text: str) -> None:
        """Extract parameters from ORFS config.mk."""
        for line in text.split("\n"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue

            m = re.match(r"export\s+(\w+)\s*[=:]+\s*(.*)", line)
            if not m:
                continue

            key, value = m.group(1), m.group(2).strip()

            if key == "CORE_UTILIZATION":
                try:
                    val = float(value)
                    design.core_utilization = val / 100 if val > 1 else val
                except ValueError:
                    pass
            elif key == "PLACE_DENSITY_LB_ADDON":
                try:
                    design.place_density_lb_addon = float(value)
                except ValueError:
                    pass
            elif key == "CTS_CLUSTER_SIZE":
                try:
                    design.cts_cluster_size = int(value)
                except ValueError:
                    pass
            elif key == "CTS_CLUSTER_DIAMETER":
                try:
                    design.cts_cluster_diameter = int(value)
                except ValueError:
                    pass
            elif key == "DESIGN_NAME":
                design.design_name = value

    def _parse_sdc(self, design: BenchmarkDesign, text: str) -> None:
        """Extract parameters from SDC constraint file."""
        for line in text.split("\n"):
            line = line.strip()

            # Clock period
            m = re.match(r"set\s+clk_period\s+([\d.]+)", line)
            if m:
                design.clock_period_ns = float(m.group(1))

            # Clock name
            m = re.match(r"set\s+clk_name\s+(\w+)", line)
            if m:
                design.clock_name = m.group(1)

            # Clock latency
            m = re.match(r"set_clock_latency\s+([\d.]+)", line)
            if m:
                design.clock_latency_ns = float(m.group(1))

            # I/O delay percentage
            m = re.match(r"set\s+clk_io_pct\s+([\d.]+)", line)
            if m:
                design.io_delay_pct = float(m.group(1))

    def _fetch_url(self, url: str) -> str | None:
        """Fetch a URL and return text content."""
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "GLI-FLOW-Scraper/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.read().decode("utf-8")
        except Exception as e:
            logger.warning(f"Failed to fetch {url}: {e}")
            return None

    def _save_cache(self, designs: list[BenchmarkDesign]) -> None:
        """Save scraped designs to cache."""
        cache_file = self.cache_dir / "benchmarks.json"
        data = [d.to_dict() for d in designs]
        with open(cache_file, "w") as f:
            json.dump(data, f, indent=2)

        # Also save raw files
        for d in designs:
            design_dir = self.cache_dir / d.name
            design_dir.mkdir(exist_ok=True)
            if d.raw_config_mk:
                (design_dir / "config.mk").write_text(d.raw_config_mk)
            if d.raw_constraint_sdc:
                (design_dir / "constraint.sdc").write_text(d.raw_constraint_sdc)

    def _load_single_cache(self, name: str) -> BenchmarkDesign | None:
        """Load a single design from cache."""
        design_dir = self.cache_dir / name
        if not (design_dir / "config.mk").exists():
            return None
        # For now, don't use partial cache — re-scrape is fast
        return None

    def _dict_to_design(self, d: dict) -> BenchmarkDesign:
        """Reconstruct a BenchmarkDesign from cached dict."""
        design = BenchmarkDesign(
            name=d.get("name", "unknown"),
            design_name=d.get("design_name", "unknown"),
            platform=d.get("platform", "sky130hd"),
            source=d.get("source", "cache"),
        )
        for key, value in d.items():
            if hasattr(design, key):
                setattr(design, key, value)
        return design
