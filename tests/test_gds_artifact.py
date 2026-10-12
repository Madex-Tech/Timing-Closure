import hashlib

from src.runners.gds_artifact import archive_gds


def test_archive_gds_records_hash_and_size(tmp_path):
    source = tmp_path / "orfs" / "6_final.gds"
    source.parent.mkdir()
    payload = b"sample-gds-data"
    source.write_bytes(payload)

    result = archive_gds(source, tmp_path / "archive", "design_v1_6_final")

    assert result is not None
    archived = tmp_path / "archive" / "design_v1_6_final.gds"
    assert archived.read_bytes() == payload
    assert result["path"] == str(archived.resolve())
    assert result["size_bytes"] == len(payload)
    assert result["sha256"] == hashlib.sha256(payload).hexdigest()


def test_archive_gds_preserves_existing_file_and_uses_next_name(tmp_path):
    source = tmp_path / "6_final.gds"
    source.write_bytes(b"new-layout")
    output_dir = tmp_path / "archive"
    output_dir.mkdir()
    original = output_dir / "design_6_final.gds"
    original.write_bytes(b"existing-layout")

    result = archive_gds(source, output_dir, "design_6_final")

    assert result is not None
    assert original.read_bytes() == b"existing-layout"
    assert (output_dir / "design_6_final_2.gds").read_bytes() == b"new-layout"


def test_archive_gds_skips_missing_or_empty_source(tmp_path):
    output_dir = tmp_path / "archive"

    assert archive_gds(tmp_path / "missing.gds", output_dir, "design") is None
    empty = tmp_path / "empty.gds"
    empty.write_bytes(b"")
    assert archive_gds(empty, output_dir, "design") is None
    assert not output_dir.exists()
