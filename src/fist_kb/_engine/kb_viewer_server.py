"""Fist KB viewer server: serve one KnowledgeBase folder to this computer's browser, read-only, and open the viewer.

`fist-kb admin viewer install` copies this file into the KnowledgeBase folder as kb-viewer-server.py, beside
kb-viewer.html and a launcher (open-kb-viewer.cmd on Windows, open-kb-viewer.sh elsewhere) that runs it:

    python kb-viewer-server.py [--folder DIR] [--port N] [--no-browser]

Standard library only, so any Python 3.8+ can run it; it never imports Fist KB and never writes. It listens on
127.0.0.1 only, answers GET and HEAD only, refuses requests addressed to any other host name (so a web page cannot
reach it through DNS rebinding), lists no folders and serves no file outside the folder. It runs until stopped
(Ctrl+C, or closing its window). The port is derived from the folder, so the browser keeps the viewer's settings
between runs; a second start for the same folder opens the browser on the running server instead.
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
import sys
import urllib.request
import webbrowser

PAGE = "kb-viewer.html"
PROBE = "/.fist-kb-viewer"  # answers {"folder": <id>} so a second start can find this server
PORT_BASE, PORT_SPAN, PORT_TRIES = 47000, 1000, 10
TYPES = {".html": "text/html; charset=utf-8", ".json": "application/json; charset=utf-8",
         ".jsonl": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8", ".txt": "text/plain; charset=utf-8"}


def folder_id(folder: str) -> str:
    return hashlib.sha256(os.path.normcase(os.path.realpath(folder)).encode("utf-8")).hexdigest()[:16]


def preferred_port(folder: str) -> int:
    return PORT_BASE + int(folder_id(folder), 16) % PORT_SPAN


def running_at(port: int, ident: str) -> bool:
    """True when a viewer server for this same folder already answers on the port."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{PROBE}", timeout=1) as response:
            return json.loads(response.read().decode("utf-8")).get("folder") == ident
    except Exception:
        return False


def handler_for(folder: str, ident: str) -> type:
    root = os.path.normcase(os.path.realpath(folder))

    class Handler(http.server.SimpleHTTPRequestHandler):
        server_version = "FistKBViewer"
        sys_version = ""
        extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map, **TYPES}

        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=root, **kwargs)

        def send_head(self):
            host = (self.headers.get("Host") or "").lower()
            port = self.server.server_address[1]
            if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
                self.send_error(403, "Only this computer's own address is served")
                return None
            path = self.path.split("?", 1)[0].split("#", 1)[0]
            if path == PROBE:
                body = json.dumps({"folder": ident}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return _Body(body)
            if path in {"", "/"}:
                self.send_response(302)
                self.send_header("Location", "/" + PAGE)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            target = os.path.normcase(os.path.realpath(self.translate_path(path)))
            if os.path.isdir(target) or not (target == root or target.startswith(root + os.sep)):
                self.send_error(404)  # no folder listings; nothing outside the folder, symbolic links included
                return None
            return super().send_head()

        def end_headers(self):
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            super().end_headers()

        def log_message(self, format, *args):  # quiet: the window shows only what the user needs
            pass

    return Handler


class _Body:
    """A file-like body for send_head, which SimpleHTTPRequestHandler copies to the client and closes."""

    def __init__(self, data: bytes):
        self.data = data

    def read(self, size: int = -1) -> bytes:
        data, self.data = self.data, b""
        return data

    def close(self) -> None:
        pass


class Server(http.server.ThreadingHTTPServer):
    # On Windows SO_REUSEADDR would let this server share a port another program is listening on.
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


def start(folder: str, port: int | None = None) -> tuple[Server | None, int]:
    """Bind a server for the folder: the requested port, else the folder's own port or one of the next few, else
    any free one. Returns (None, port) when a server for this folder already runs on one of those ports."""
    ident = folder_id(folder)
    first = preferred_port(folder)
    candidates = [port] if port else [first + i for i in range(PORT_TRIES)] + [0]
    handler = handler_for(folder, ident)
    for candidate in candidates:
        try:
            return Server(("127.0.0.1", candidate), handler), candidate
        except OSError:
            if port:
                raise
            if candidate and running_at(candidate, ident):  # probed only when busy: a refused probe is slow on Windows
                return None, candidate
    raise OSError("no free port on 127.0.0.1")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve a Fist KB KnowledgeBase folder to the viewer on this computer.")
    parser.add_argument("--folder", default=os.path.dirname(os.path.abspath(__file__)),
                        help="The KnowledgeBase folder (default: the folder of this file)")
    parser.add_argument("--port", type=int, help="Use this port on 127.0.0.1 (default: one derived from the folder)")
    parser.add_argument("--no-browser", action="store_true", help="Print the address; do not open a browser")
    options = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # redirected on Windows, the default encoding may not fit the folder name
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    folder = os.path.abspath(options.folder)
    if not os.path.isfile(os.path.join(folder, PAGE)) or not os.path.isfile(os.path.join(folder, "core.json")):
        print(f"Fist KB viewer: {folder} has no {PAGE} and core.json; run `fist-kb admin viewer install`.",
              file=sys.stderr)
        return 1
    try:
        server, port = start(folder, options.port)
    except OSError as error:
        print(f"Fist KB viewer: could not listen on 127.0.0.1: {error}", file=sys.stderr)
        return 1
    if server is not None:
        port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/{PAGE}"
    if server is None:
        print(f"The Fist KB viewer for this folder is already running: {url}", flush=True)
        if not options.no_browser:
            webbrowser.open(url)
        return 0
    print(f"Fist KB viewer: {url}\nServing {folder} to this computer only, read-only. "
          "Press Ctrl+C or close this window to stop.", flush=True)
    if not options.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
