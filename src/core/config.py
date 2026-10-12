"""
Configuration management — loads YAML configs for designs, agents, and runs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class LLMConfig:
    """Configuration for the LLM backend."""
    provider: str = "aicredits"          # "aicredits", "anthropic", "openai", "local"
    model: str = "meta-llama/llama-3.1-8b-instruct"
    temperature: float = 0.3
    max_tokens: int = 4096
    api_key_env: str = "AICREDITS_API_KEY"  # Env var name for the API key
    base_url: str = "https://api.aicredits.in/v1"  # OpenAI-compatible endpoint


@dataclass
class DesignSpec:
    """Specification for a target design."""
    name: str = "aes"
    platform: str = "sky130hd"         # PDK platform
    verilog_path: str = ""             # Path to gate-level netlist
    sdc_path: str = ""                 # Path to timing constraints
    lef_paths: list[str] = field(default_factory=list)
    liberty_paths: list[str] = field(default_factory=list)

    # If using ORFS built-in designs
    orfs_design: str = ""              # e.g., "aes" — uses ORFS's bundled files
    orfs_platform: str = "sky130hd"


@dataclass
class RunConfig:
    """Configuration for a pipeline run."""
    # Exploration
    num_variants: int = 5              # How many design variants to generate
    max_parallel_runs: int = 3         # Max concurrent ORFS runs
    max_iterations: int = 3            # Optimization iterations

    # Timing targets
    target_wns_ps: float = 0.0        # Target WNS (0 = just meet timing)
    target_setup_margin_ps: float = 50.0  # Extra margin beyond 0

    # Evaluation weights (for weighted scoring when Pareto has ties)
    weight_timing: float = 0.4
    weight_power: float = 0.25
    weight_area: float = 0.2
    weight_drc: float = 0.15

    # Output
    output_dir: str = "./results"
    save_all_runs: bool = True         # Keep artifacts from all runs, not just best


@dataclass
class AgentConfig:
    """Configuration for which agents to enable and their settings."""
    enable_timing_agent: bool = True
    enable_power_agent: bool = True
    enable_congestion_agent: bool = True
    enable_optimizer: bool = True
    enable_reviewer: bool = True

    # Reviewer strictness (how many risk categories to check)
    reviewer_check_categories: int = 10

    # Optimizer recombination strategy
    optimizer_strategy: str = "pareto_guided"  # "pareto_guided", "best_single", "weighted"


@dataclass
class SystemConfig:
    """Top-level system configuration."""
    llm: LLMConfig = field(default_factory=LLMConfig)
    design: DesignSpec = field(default_factory=DesignSpec)
    run: RunConfig = field(default_factory=RunConfig)
    agents: AgentConfig = field(default_factory=AgentConfig)

    @classmethod
    def from_yaml(cls, path: str | Path) -> SystemConfig:
        """Load configuration from a YAML file."""
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"Config file not found: {path}")

        with open(path) as f:
            raw = yaml.safe_load(f)

        config = cls()

        if "llm" in raw:
            config.llm = LLMConfig(**raw["llm"])
        if "design" in raw:
            config.design = DesignSpec(**raw["design"])
        if "run" in raw:
            config.run = RunConfig(**raw["run"])
        if "agents" in raw:
            config.agents = AgentConfig(**raw["agents"])

        return config

    def to_yaml(self, path: str | Path) -> None:
        """Save configuration to a YAML file."""
        from dataclasses import asdict
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            yaml.dump(asdict(self), f, default_flow_style=False, sort_keys=False)
