import subprocess

from src.analyzers import sv2v_support


def test_package_import_detection_ignores_comments(tmp_path):
    source = tmp_path / "design.sv"
    source.write_text(
        "// import fake_pkg::*;\n"
        "module design;\n"
        "  import ibex_pkg::*;\n"
        "endmodule\n",
        encoding="utf-8",
    )

    assert sv2v_support.has_wildcard_package_import([source])

    source.write_text("// import ibex_pkg::*;\nmodule design; endmodule\n", encoding="utf-8")
    assert not sv2v_support.has_wildcard_package_import([source])


def test_package_import_conversion_is_manifested_and_synthesis_defined(tmp_path, monkeypatch):
    package = tmp_path / "00_pkg.sv"
    package.write_text("package test_pkg; endpackage\n", encoding="utf-8")
    top = tmp_path / "top.sv"
    top.write_text("module top; import test_pkg::*; endmodule\n", encoding="utf-8")
    monkeypatch.setattr(sv2v_support, "_resolve_sv2v", lambda: "sv2v")
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if "--version" in command:
            return subprocess.CompletedProcess(command, 0, stdout="sv2v test\n", stderr="")
        output_arg = next(item for item in command if item.startswith("--write="))
        output_dir = tmp_path / "converted_parent" / output_arg.split("=", 1)[1].split("/")[-1]
        (output_dir / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(sv2v_support.subprocess, "run", fake_run)
    converted, metadata = sv2v_support.convert_wildcard_package_rtl(
        [top, package], "top", tmp_path / "converted_parent"
    )

    assert [path.name for path in converted] == ["top.v"]
    assert metadata["tool"] == "sv2v"
    assert metadata["version"] == "sv2v test"
    assert metadata["defines"] == ["SYNTHESIS"]
    conversion_command = calls[0]
    assert conversion_command[1:3] == ["-D", "SYNTHESIS"]
    assert conversion_command.index(str(package)) < conversion_command.index(str(top))
