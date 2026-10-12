from types import SimpleNamespace

from gli_flow import apply_exact_rtl_proposals


def test_exact_ai_rtl_proposal_replaces_unique_snippet():
    original = "always_ff @(posedge clk) count <= count + 1'b1;\n"
    change = SimpleNamespace(
        code_before="always_ff @(posedge clk) count <= count + 1'b1;",
        code_after="always_ff @(posedge clk) count <= count + 8'd1;",
    )

    assert apply_exact_rtl_proposals(original, [change]) == (
        "always_ff @(posedge clk) count <= count + 8'd1;\n"
    )


def test_exact_ai_rtl_proposal_rejects_ambiguous_or_missing_snippets():
    ambiguous = "count <= count + 1'b1;\ncount <= count + 1'b1;\n"
    change = SimpleNamespace(
        code_before="count <= count + 1'b1;",
        code_after="count <= count + 8'd1;",
    )

    assert apply_exact_rtl_proposals(ambiguous, [change]) is None
    assert apply_exact_rtl_proposals("count <= count;\n", [change]) is None


def test_exact_ai_rtl_proposal_requires_before_and_after():
    change = SimpleNamespace(code_before="count <= 1'b0;", code_after="")

    assert apply_exact_rtl_proposals("count <= 1'b0;\n", [change]) is None
