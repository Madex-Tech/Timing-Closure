import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request

import pytest

from src.gui.monaco_editor import MonacoEditorServer


@pytest.fixture
def editor(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    target = project / "rtl.sv"
    target.write_bytes(b"module demo;\r\nendmodule\r\n")
    editor_root = tmp_path / "editor"
    (editor_root / "build").mkdir(parents=True)
    (editor_root / "index.html").write_text("editor", encoding="utf-8")
    (editor_root / "build" / "app.bundle.js").write_text("bundle", encoding="utf-8")
    (editor_root / "build" / "editor.worker.bundle.js").write_text("worker", encoding="utf-8")
    server = MonacoEditorServer(editor_root)
    url = server.url_for_file(target, project)
    try:
        yield server, project, target, url
    finally:
        server.close()


def _request(url, token, *, method="GET", payload=None):
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        return urllib.request.urlopen(request)
    except urllib.error.HTTPError as error:
        return error


def _api_url(url):
    parts = urllib.parse.urlsplit(url)
    token = urllib.parse.parse_qs(parts.fragment).get("token", [""])[0]
    query = urllib.parse.urlencode({"path": urllib.parse.parse_qs(parts.query)["file"][0]})
    return f"{parts.scheme}://{parts.netloc}/api/file?{query}", token


def test_editor_serves_bundled_html_and_assets(editor):
    _, _, _, url = editor
    root = urllib.parse.urlsplit(url)
    for path, expected in (("/editor.html", b"editor"), ("/build/app.bundle.js", b"bundle")):
        with urllib.request.urlopen(f"{root.scheme}://{root.netloc}{path}") as response:
            assert response.read() == expected


def test_editor_loads_and_saves_utf8_with_line_endings(editor):
    _, _, target, url = editor
    api_url, token = _api_url(url)
    with _request(api_url, token) as response:
        loaded = json.loads(response.read())
    assert loaded["content"] == "module demo;\r\nendmodule\r\n"
    assert loaded["newline"] == "\r\n"
    save = {
        "content": "module updated;\nendmodule\n",
        "revision": loaded["revision"],
        "bom": False,
        "newline": loaded["newline"],
    }
    with _request(api_url, token, method="POST", payload=save) as response:
        result = json.loads(response.read())
    assert target.read_bytes() == b"module updated;\r\nendmodule\r\n"
    assert result["revision"] == hashlib.sha256(target.read_bytes()).hexdigest()


def test_editor_rejects_stale_save_without_overwriting_newer_file(editor):
    _, _, target, url = editor
    api_url, token = _api_url(url)
    with _request(api_url, token) as response:
        loaded = json.loads(response.read())
    target.write_text("newer source\n", encoding="utf-8")
    stale = {"content": "overwrite\n", "revision": loaded["revision"]}
    response = _request(api_url, token, method="POST", payload=stale)
    assert response.code == 409
    assert target.read_text(encoding="utf-8") == "newer source\n"


def test_editor_rejects_unauthorized_and_out_of_project_files(editor, tmp_path):
    _, project, _, url = editor
    api_url, _token = _api_url(url)
    request = urllib.request.Request(api_url)
    with pytest.raises(urllib.error.HTTPError) as denied:
        urllib.request.urlopen(request)
    assert denied.value.code == 403

    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    server, _, _, _ = editor
    with pytest.raises(ValueError, match="inside the opened project"):
        server.url_for_file(outside, project)


def test_editor_rejects_binary_layout_files(editor, tmp_path):
    server, project, _, _ = editor
    gds = project / "layout.gds"
    gds.write_bytes(b"\x00\x01")
    with pytest.raises(ValueError, match="text files"):
        server.url_for_file(gds, project)
