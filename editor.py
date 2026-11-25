#!/usr/bin/env python3
"""Serve an editable local TeX document and its compiled PDF on localhost."""

import argparse
from collections import OrderedDict
import contextlib
from dataclasses import dataclass, field
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
from urllib.parse import parse_qs, urlsplit
import webbrowser


MAX_SOURCE = 4 * 1024 * 1024
MAX_REQUEST = MAX_SOURCE * 6 + 1024
MAX_REFERENCE = 32 * 1024 * 1024
POLL_SECONDS = 0.4
BUILD_TIMEOUT = 90
PREVIEWS_KEPT = 3


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def version(data):
    return hashlib.sha256(data).hexdigest()


def command(args, cwd, timeout):
    try:
        result = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=timeout,
                                env={**os.environ, "LC_ALL": "C"})
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{Path(args[0]).name} timed out after {timeout} seconds.") from None
    log = result.stdout.decode("utf-8", "replace")
    if result.returncode:
        raise RuntimeError(log.strip()[-8000:] or f"{Path(args[0]).name} exited with {result.returncode}.")
    return log


@dataclass
class Preview:
    folder: Path
    pages: int
    readers: int = 0
    render_lock: threading.Lock = field(default_factory=threading.Lock)


class Editor:
    def __init__(self, source, cache, tools):
        self.source = source
        self.project = source.parent
        self.project_id = version(os.fsencode(source))
        self.cache = cache
        self.tools = tools
        self.lock = threading.RLock()
        self.wakeup = threading.Event()
        self.stop = threading.Event()
        self.generation = 0
        self.attempted = -1
        self.source_version = ""
        self.pdf_version = ""
        self.build_id = ""
        self.pages = 0
        self.state = "building"
        self.error = ""
        self.previews = OrderedDict()
        self.references = OrderedDict()
        self.reference_cache = self.cache / "references"
        self.reference_cache.mkdir()
        self.token = secrets.token_urlsafe(32)

    def read(self):
        # Reject special files and symlinks, even if the main path changed on disk.
        fd = os.open(self.source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode):
                raise OSError(f"{self.source.name} must be a regular file.")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(MAX_SOURCE + 1)
        finally:
            os.close(fd)
        if len(raw) > MAX_SOURCE:
            raise OSError(f"{self.source.name} exceeds 4 MiB.")
        raw.decode("utf-8")
        return raw, stat.S_IMODE(meta.st_mode)

    def queue_build(self):
        self.generation += 1
        self.state, self.error = "building", ""
        self.wakeup.set()

    def observe(self):
        with self.lock:
            try:
                raw, mode = self.read()
            except (OSError, UnicodeError) as exc:
                if self.source_version:
                    self.generation += 1
                self.source_version = ""
                self.state, self.error = "error", str(exc)
                raise
            digest = version(raw)
            if digest != self.source_version:
                self.source_version = digest
                self.queue_build()
            return raw, digest, mode

    def save(self, text, expected):
        raw = text.encode("utf-8")
        if len(raw) > MAX_SOURCE:
            raise RequestError(413, "Source exceeds 4 MiB.")
        with self.lock:
            old, current, mode = self.observe()
            if current != expected:
                raise RequestError(409, "The source changed on disk. Review both versions before saving.")
            if old == raw:
                return current
            staged = None
            try:
                with tempfile.NamedTemporaryFile(dir=self.project, prefix=".latex-save-",
                                                 delete=False) as stream:
                    staged = Path(stream.name)
                    os.fchmod(stream.fileno(), mode)
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                if self.observe()[1] != expected:
                    raise RequestError(409, "The source changed on disk during save.")
                os.replace(staged, self.source)
                staged = None
            finally:
                if staged is not None:
                    staged.unlink(missing_ok=True)
            self.observe()
            return version(raw)

    def request_build(self, expected, force):
        with self.lock:
            _, current, _ = self.observe()
            if current != expected:
                raise RequestError(409, "The source changed on disk before compilation.")
            if self.state == "error" or (force and self.state == "ready"):
                self.queue_build()
            return self.status()

    def status(self):
        with self.lock:
            with contextlib.suppress(OSError, UnicodeError):
                self.observe()
            return dict(document=self.source.name, projectId=self.project_id, state=self.state,
                        sourceVersion=self.source_version, pdfVersion=self.pdf_version,
                        buildId=self.build_id, pages=self.pages, error=self.error)

    def build(self, generation, digest, snapshot):
        with tempfile.TemporaryDirectory(prefix="compile-", dir=self.cache) as work:
            scratch = Path(work)
            inputs = scratch / "input"
            inputs.mkdir()
            staged = inputs / self.source.name
            staged.write_bytes(snapshot)
            for resource in self.project.iterdir():
                if resource.name.startswith(".") or resource == self.source:
                    continue
                (inputs / resource.name).symlink_to(resource, target_is_directory=resource.is_dir())
            command([self.tools["tectonic"], "--only-cached", "--untrusted",
                     "--outdir", str(scratch), "--", str(staged)], inputs, BUILD_TIMEOUT)
            pdf = scratch / staged.with_suffix(".pdf").name
            pages = self.pdf_pages(pdf)
            with self.lock:
                self.observe()
                if self.generation != generation:
                    return
                # Each published PDF owns its PNG files, even after undo or a forced rebuild.
                build_id = secrets.token_hex(16)
                folder = self.cache / build_id
                folder.mkdir()
                os.replace(pdf, folder / "document.pdf")
                self.previews[build_id] = Preview(folder, pages)
                self.build_id, self.pdf_version, self.pages = build_id, digest, pages
                self.state, self.error = "ready", ""
                self.prune_previews(self.previews)

    def pdf_pages(self, pdf):
        info = command([self.tools["pdfinfo"], str(pdf)], pdf.parent, 12)
        match = re.search(r"(?m)^Pages:\s*([1-9][0-9]*)\s*$", info)
        if not match:
            raise RuntimeError("The PDF has no pages.")
        return int(match[1])

    def add_reference(self, data):
        if not data.startswith(b"%PDF-"):
            raise RequestError(400, "Choose a PDF file.")
        with tempfile.TemporaryDirectory(prefix="reference-", dir=self.reference_cache) as work:
            incoming = Path(work) / "document.pdf"
            incoming.write_bytes(data)
            try:
                pages = self.pdf_pages(incoming)
            except RuntimeError:
                raise RequestError(400, "Poppler could not read the PDF. Check that it opens without a password.") from None
            with self.lock:
                reference_id = secrets.token_hex(16)
                folder = self.reference_cache / reference_id
                folder.mkdir()
                os.replace(incoming, folder / incoming.name)
                self.references[reference_id] = Preview(folder, pages)
                self.prune_previews(self.references)
        return {"referenceId": reference_id, "pages": pages}

    def run(self):
        while not self.stop.is_set():
            self.wakeup.clear()
            generation = None
            try:
                with self.lock:
                    snapshot, digest, _ = self.observe()
                    if self.attempted != self.generation:
                        generation = self.generation
                        self.attempted = generation
                if generation is not None:
                    self.build(generation, digest, snapshot)
            except Exception as exc:
                with self.lock:
                    if generation is not None and self.generation == generation:
                        self.state, self.error = "error", str(exc)
            self.wakeup.wait(POLL_SECONDS)

    def prune_previews(self, versions):
        for preview_id in list(versions)[:-PREVIEWS_KEPT]:
            record = versions[preview_id]
            if record.readers == 0:
                versions.pop(preview_id)
                shutil.rmtree(record.folder, ignore_errors=True)

    def preview(self, preview_id, page=None, reference=False):
        with self.lock:
            versions = self.references if reference else self.previews
            record = versions.get(preview_id if reference else (preview_id or self.build_id))
            if record is None:
                raise RequestError(404, "That PDF preview is no longer available.")
            if page is not None and not 1 <= page <= record.pages:
                raise RequestError(400, "Page number is out of range.")
            record.readers += 1
        try:
            pdf = record.folder / "document.pdf"
            if page is None:
                return pdf.read_bytes(), "application/pdf"
            png = record.folder / f"page-{page}.png"
            with record.render_lock:
                if not png.is_file():
                    with tempfile.TemporaryDirectory(dir=record.folder) as work:
                        prefix = Path(work) / "page"
                        command([self.tools["pdftoppm"], "-f", str(page), "-l", str(page),
                                 "-singlefile", "-scale-to", "2200", "-png", str(pdf), str(prefix)],
                                record.folder, 25)
                        os.replace(prefix.with_suffix(".png"), png)
            return png.read_bytes(), "image/png"
        finally:
            with self.lock:
                record.readers -= 1
                self.prune_previews(versions)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body, media):
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.reply(status, body, "application/json; charset=utf-8")

    def require_token(self, host, token):
        if (self.headers.get("Origin") != f"http://{host}" or not secrets.compare_digest(
                self.headers.get("X-Editor-Token", "").encode("utf-8"), token.encode("ascii"))):
            raise RequestError(403, "Reload the editor to obtain a valid save token.")

    def read_body(self, media, maximum):
        if self.headers.get_content_type() != media:
            raise RequestError(415, f"Expected {media}.")
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise RequestError(411, "Missing or invalid content length.") from None
        if not 0 < size <= maximum:
            raise RequestError(413, "Request exceeds the size limit.")
        data = self.rfile.read(size)
        if len(data) != size:
            raise RequestError(400, "Incomplete request body.")
        return data

    def read_post(self):
        data = self.read_body("application/json", MAX_REQUEST)
        try:
            obj = json.loads(data)
        except ValueError:
            raise RequestError(400, "Invalid JSON.") from None
        if not isinstance(obj, dict) or not isinstance(obj.get("version"), str):
            raise RequestError(400, "A source version is required.")
        return obj

    def process(self, post):
        port = self.server.server_port
        host = self.headers.get("Host", "")
        if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            raise RequestError(403, "Invalid localhost address.")
        path = urlsplit(self.path)
        if path.scheme or path.netloc:
            raise RequestError(400, "Invalid path.")
        editor = self.server.editor
        if post:
            if path.path not in {"/api/source", "/api/compile", "/api/reference"}:
                raise RequestError(404, "Not found.")
            self.require_token(host, editor.token)
            if path.path == "/api/reference":
                data = self.read_body("application/pdf", MAX_REFERENCE)
                return self.json(200, editor.add_reference(data))
            obj = self.read_post()
            if path.path == "/api/compile":
                return self.json(200, editor.request_build(obj["version"], obj.get("force") is True))
            if not isinstance(obj.get("text"), str):
                raise RequestError(400, "Source text is required.")
            try:
                digest = editor.save(obj["text"], obj["version"])
            except UnicodeEncodeError:
                raise RequestError(400, "Source text must be valid UTF-8.") from None
            return self.json(200, {"version": digest})
        if path.path == "/":
            template = Path(__file__).with_name("editor.html").read_text(encoding="utf-8")
            html = template.replace("__EDITOR_TOKEN__", editor.token).encode()
            return self.reply(200, html, "text/html; charset=utf-8")
        if path.path == "/api/source":
            raw, digest, _ = editor.observe()
            return self.json(200, dict(text=raw.decode("utf-8"), version=digest, projectId=editor.project_id))
        if path.path == "/api/status":
            return self.json(200, editor.status())
        if path.path in {"/api/page", "/preview.pdf", "/api/reference/page", "/reference.pdf"}:
            query = parse_qs(path.query)
            page = None
            if path.path.endswith("/page"):
                try:
                    page = int(query.get("n", ["1"])[0])
                except ValueError:
                    raise RequestError(400, "Invalid page number.") from None
            reference = path.path in {"/api/reference/page", "/reference.pdf"}
            body, media = editor.preview(query.get("v", [""])[0], page, reference)
            return self.reply(200, body, media)
        raise RequestError(404, "Not found.")

    def dispatch(self, post=False):
        try:
            self.process(post)
        except RequestError as exc:
            self.json(exc.status, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except (OSError, UnicodeError, RuntimeError) as exc:
            self.json(500, {"error": str(exc)})

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch(post=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path.cwd(), help="folder containing the main TeX file")
    parser.add_argument("--main", default="main.tex", help="name of the main .tex file")
    parser.add_argument("--port", type=int, default=18764, help="loopback port, or 0 for an available port")
    parser.add_argument("--open", action="store_true", help="open the address in the default browser")
    args = parser.parse_args()
    if Path(args.main).name != args.main or not args.main.endswith(".tex"):
        parser.error("--main must be a .tex filename directly under --project")
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    source = args.project.resolve() / args.main
    if source.is_symlink() or not source.is_file():
        parser.error(f"Main file must be an existing regular file: {source}")
    tools = {name: shutil.which(name) for name in ("tectonic", "pdfinfo", "pdftoppm")}
    for name, path in tools.items():
        if not path:
            parser.error(f"Missing executable: {name}. See the README for setup.")
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError as exc:
        parser.error(f"Could not listen on localhost: {exc}")
    with server, tempfile.TemporaryDirectory(prefix="codex-latex-editor-") as cache:
        editor = Editor(source, Path(cache), tools)
        server.editor = editor
        worker = threading.Thread(target=editor.run, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_port}/"
        print(url, flush=True)
        try:
            if args.open:
                threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            editor.stop.set()
            editor.wakeup.set()
            worker.join(BUILD_TIMEOUT + 15)


if __name__ == "__main__":
    main()
