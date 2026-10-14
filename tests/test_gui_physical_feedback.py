from __future__ import annotations

from gli_timing_closure_gui import GLITimingClosureApp


class _Canvas:
    def __init__(self, width: int, height: int):
        self.width = width
        self.height = height
        self.items: list[tuple[str, tuple, dict]] = []
        self.options = {}

    def delete(self, *_args):
        self.items.clear()

    def winfo_width(self):
        return self.width

    def winfo_height(self):
        return self.height

    def configure(self, **options):
        self.options.update(options)

    def create_text(self, *args, **options):
        self.items.append(("text", args, options))

    def create_rectangle(self, *args, **options):
        self.items.append(("rectangle", args, options))

    def create_line(self, *args, **options):
        self.items.append(("line", args, options))


class _Label:
    def __init__(self):
        self.options = {}

    def configure(self, **options):
        self.options.update(options)


def test_seg_ccr_visualization_draws_reported_path_and_ranked_causes():
    app = GLITimingClosureApp.__new__(GLITimingClosureApp)
    app.seg_graph_canvas = _Canvas(900, 220)
    app.ccr_graph_canvas = _Canvas(900, 165)
    app.seg_graph_caption = _Label()
    app.ccr_graph_caption = _Label()
    app._selected_physical_feedback_index = 0
    app._physical_feedback_records = [{
        "wns_ns": -0.12,
        "seg_path_graph": {
            "source": "u_start/Q",
            "endpoint": "u_end/D",
            "slack_ns": -0.15,
            "scope": "worst detailed setup path among paths printed by OpenSTA",
            "cells": [{
                "id": "top/u_logic/U1",
                "cell_type": "NAND2_X1",
                "incremental_delay_ns": 0.08,
                "order": 0,
            }],
        },
        "ccr": {
            "causal_edges": [{
                "rank": 1,
                "cause": "Place density changed",
                "score": 0.75,
                "evidence": ["WNS degraded by 0.12 ns"],
            }],
        },
    }]

    app._draw_seg_ccr_graphs()

    seg_kinds = [item[0] for item in app.seg_graph_canvas.items]
    ccr_kinds = [item[0] for item in app.ccr_graph_canvas.items]
    assert seg_kinds.count("rectangle") == 3
    assert seg_kinds.count("line") == 2
    assert ccr_kinds.count("rectangle") == 2
    assert "Full-design WNS -0.120 ns" in app.seg_graph_caption.options["text"]
    assert "not probabilities" in app.ccr_graph_caption.options["text"]


def test_seg_ccr_visualization_has_explicit_empty_states():
    app = GLITimingClosureApp.__new__(GLITimingClosureApp)
    app.seg_graph_canvas = _Canvas(700, 180)
    app.ccr_graph_canvas = _Canvas(700, 150)
    app.seg_graph_caption = _Label()
    app.ccr_graph_caption = _Label()
    app._selected_physical_feedback_index = 0
    app._physical_feedback_records = [{"wns_ns": 0.2}]

    app._draw_seg_ccr_graphs()

    seg_messages = [item[2].get("text", "") for item in app.seg_graph_canvas.items]
    ccr_messages = [item[2].get("text", "") for item in app.ccr_graph_canvas.items]
    assert any("No detailed setup path" in message for message in seg_messages)
    assert any("CCR comparison is not available" in message for message in ccr_messages)
