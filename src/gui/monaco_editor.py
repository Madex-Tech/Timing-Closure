"""Small, loopback-only Monaco editor service for project text files."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import secrets
import tempfile
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

EDITABLE_SUFFIXES = {
    ".sv", ".svh", ".v", ".vh", ".sdc", ".tcl", ".mk", ".py", ".json",
    ".yaml", ".yml", ".md", ".txt", ".rpt", ".log", ".sh", ".csv", ".xml",
    ".toml", ".ini", ".bat", ".ps1", ".vhd", ".vhdl", ".c", ".h", ".hpp",
}
MAX_FILE_BYTES = 8 * 1024 * 1024


class _EditorHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], owner: MonacoEditorServer) -> None:
        self.owner = owner
        super().__init__(address, _EditorRequestHandler)


class _EditorRequestHandler(BaseHTTPRequestHandler):
    server: _EditorHTTPServer

    def log_message(self, _format: str, *_args: Any) -> None:
        return

    def _json(self, status: int, value: dict[str, Any]) -> None:
        payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _session_root(self) -> Path | None:
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            return None
        with self.server.owner._lock:
            return self.server.owner._sessions.get(token)

    def _resolve_file(self, root: Path, raw_path: str) -> Path | None:
        try:
            candidate = Path(raw_path).expanduser().resolve(strict=True)
            candidate.relative_to(root)
        except (OSError, RuntimeError, ValueError):
            return None
        if not candidate.is_file() or candidate.suffix.lower() not in EDITABLE_SUFFIXES:
            return None
        return candidate

    def _serve_asset(self, request_path: str) -> bool:
        owner = self.server.owner
        if request_path == "/editor.html":
            asset = owner.editor_directory / "index.html"
        elif request_path.startswith("/build/"):
            relative = urllib.parse.unquote(request_path.removeprefix("/build/"))
            try:
                asset = (owner.editor_directory / "build" / relative).resolve(strict=True)
                asset.relative_to((owner.editor_directory / "build").resolve(strict=True))
            except (OSError, RuntimeError, ValueError):
                self._json(404, {"error": "Editor asset not found."})
                return True
        else:
            return False
        if not asset.is_file():
            self._json(404, {"error": "Editor asset not found."})
            return True
        payload = asset.read_bytes()
        content_type = mimetypes.guess_type(asset.name)[0] or "application/octet-stream"
        if asset.suffix.lower() in {".js", ".mjs"}:
            content_type = "text/javascript"
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8" if content_type.startswith("text/") else content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)
        return True

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if self._serve_asset(urllib.parse.unquote(parsed.path)):
            return
        if parsed.path != "/api/file":
            self._json(404, {"error": "Not found."})
            return
        root = self._session_root()
        if root is None:
            self._json(403, {"error": "Editor session is not authorized."})
            return
        params = urllib.parse.parse_qs(parsed.query)
        raw_path = params.get("path", [""])[0]
        file_path = self._resolve_file(root, raw_path)
        if file_path is None:
            self._json(403, {"error": "This file is outside the project or is not an editable text file."})
            return
        try:
            raw = file_path.read_bytes()
            if len(raw) > MAX_FILE_BYTES:
                self._json(413, {"error": "File is larger than the 8 MiB editor limit."})
                return
            has_bom = raw.startswith(b"\xef\xbb\xbf")
            text = raw.decode("utf-8-sig", errors="strict")
        except UnicodeDecodeError:
            self._json(415, {"error": "File is not valid UTF-8 text and cannot be edited here."})
            return
        except OSError as exc:
            self._json(500, {"error": str(exc)})
            return
        relative = file_path.relative_to(root).as_posix()
        newline = "\r\n" if b"\r\n" in raw else "\n"
        self._json(200, {
            "path": relative,
            "name": file_path.name,
            "content": text,
            "revision": hashlib.sha256(raw).hexdigest(),
            "bom": has_bom,
            "newline": newline,
        })

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != "/api/file":
            self._json(404, {"error": "Not found."})
            return
        root = self._session_root()
        if root is None:
            self._json(403, {"error": "Editor session is not authorized."})
            return
        params = urllib.parse.parse_qs(parsed.query)
        raw_path = params.get("path", [""])[0]
        file_path = self._resolve_file(root, raw_path)
        if file_path is None:
            self._json(403, {"error": "This file is outside the project or is not an editable text file."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._json(400, {"error": "Invalid request size."})
            return
        if length <= 0 or length > MAX_FILE_BYTES + 64 * 1024:
            self._json(413, {"error": "Invalid or oversized save request."})
            return
        try:
            request = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"error": "Invalid save request."})
            return
        if not isinstance(request, dict) or not isinstance(request.get("content"), str):
            self._json(400, {"error": "Save request must contain text content."})
            return
        content = request["content"]
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            self._json(413, {"error": "File is larger than the 8 MiB editor limit."})
            return
        try:
            current = file_path.read_bytes()
        except OSError as exc:
            self._json(500, {"error": str(exc)})
            return
        if hashlib.sha256(current).hexdigest() != request.get("revision"):
            self._json(409, {"error": "The file changed on disk. Reload it before saving to avoid overwriting newer changes."})
            return

        newline = "\r\n" if request.get("newline") == "\r\n" else "\n"
        normalized = content.replace("\r\n", "\n").replace("\r", "\n")
        payload = normalized.replace("\n", newline).encode("utf-8")
        if request.get("bom") is True:
            payload = b"\xef\xbb\xbf" + payload
        temporary_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", prefix=".gli-flow-save-", suffix=".tmp",
                dir=file_path.parent, delete=False,
            ) as temporary:
                temporary.write(payload)
                temporary.flush()
                os.fsync(temporary.fileno())
                temporary_path = temporary.name
            if hashlib.sha256(file_path.read_bytes()).hexdigest() != request.get("revision"):
                self._json(409, {"error": "The file changed while saving. Reload it before saving again."})
                return
            os.replace(temporary_path, file_path)
            temporary_path = None
        except OSError as exc:
            self._json(500, {"error": str(exc)})
            return
        finally:
            if temporary_path:
                try:
                    os.unlink(temporary_path)
                except OSError:
                    pass
        self._json(200, {"revision": hashlib.sha256(payload).hexdigest()})


class MonacoEditorServer:
    """Serves bundled Monaco and project files only on localhost."""

    def __init__(self, editor_directory: str | Path) -> None:
        self.editor_directory = Path(editor_directory).resolve()
        self._sessions: dict[str, Path] = {}
        self._lock = threading.RLock()
        self._httpd: _EditorHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _start(self) -> None:
        if self._httpd is not None:
            return
        self._httpd = _EditorHTTPServer(("127.0.0.1", 0), self)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="gli-monaco-localhost", daemon=True)
        self._thread.start()

    def url_for_file(self, path: str | Path, project_root: str | Path) -> str:
        root = Path(project_root).expanduser().resolve(strict=True)
        file_path = Path(path).expanduser().resolve(strict=True)
        try:
            file_path.relative_to(root)
        except ValueError as exc:
            raise ValueError("Choose a file inside the opened project.") from exc
        if not file_path.is_file() or file_path.suffix.lower() not in EDITABLE_SUFFIXES:
            raise ValueError("Monaco can open project text files such as RTL, SDC, reports, and source code.")
        if file_path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError("This file is larger than the 8 MiB Monaco editor limit.")
        if not (self.editor_directory / "index.html").is_file() or not (self.editor_directory / "build" / "app.bundle.js").is_file():
            raise RuntimeError("Monaco editor assets are missing. Rebuild the GLI-Flow package.")
        self._start()
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions[token] = root
        assert self._httpd is not None
        port = self._httpd.server_address[1]
        query = urllib.parse.urlencode({"file": str(file_path)})
        return f"http://127.0.0.1:{port}/editor.html?{query}#token={token}"

    def close(self) -> None:
        httpd, thread = self._httpd, self._thread
        self._httpd = None
        self._thread = None
        with self._lock:
            self._sessions.clear()
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2)


def launch_monaco_url(url: str) -> None:
    """Open a compact Edge app window, falling back to the default browser."""
    import os
    import shutil
    import subprocess

    candidates = [
        shutil.which("msedge.exe"),
        str(Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft/Edge/Application/msedge.exe"),
        str(Path(os.environ.get("ProgramFiles", "")) / "Microsoft/Edge/Application/msedge.exe"),
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Edge/Application/msedge.exe"),
    ]
    edge = next((candidate for candidate in candidates if candidate and Path(candidate).is_file()), None)
    if edge:
        subprocess.Popen(
            [edge, f"--app={url}", "--window-size=1180,760", "--no-first-run"],
            close_fds=True,
        )
        return
    if not webbrowser.open(url):
        raise RuntimeError("Microsoft Edge was not found and the default browser could not be opened.")
