from pathlib import Path

import pytest

from gli_flow import _resolve_inference_caller, collect_rtl_files


def test_no_ai_does_not_construct_external_llm_callers():
    def unexpected_factory():
        pytest.fail("LLM caller factory must not run when --no-ai is set")

    assert _resolve_inference_caller(
        True,
        unexpected_factory,
        unexpected_factory,
    ) is None


def test_inference_prefers_rtl_caller_and_falls_back_to_optimizer():
    rtl_caller = object()
    optimizer_caller = object()

    assert _resolve_inference_caller(
        False,
        lambda: rtl_caller,
        lambda: optimizer_caller,
    ) is rtl_caller
    assert _resolve_inference_caller(
        False,
        lambda: None,
        lambda: optimizer_caller,
    ) is optimizer_caller


def test_collect_rtl_files_keeps_systemverilog_include_dependencies(tmp_path: Path):
    (tmp_path / "top.sv").write_text('`include "defs.svh"\nmodule top; endmodule\n')
    (tmp_path / "defs.svh").write_text("`define WIDTH 32\n")
    (tmp_path / "notes.txt").write_text("not RTL\n")

    assert [path.name for path in collect_rtl_files(tmp_path)] == [
        "defs.svh",
        "top.sv",
    ]
