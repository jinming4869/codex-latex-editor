#!/usr/bin/env python3
"""Edit a local TeX document or a PDF on localhost."""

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
from urllib.parse import parse_qs, quote, unquote, urlsplit
import webbrowser

from pdf_document import PDF_AVAILABLE, PdfDocument, PdfError


MAX_SOURCE = 4 * 1024 * 1024
MAX_REQUEST = MAX_SOURCE * 6 + 1024
MAX_PDF_BYTES = 32 * 1024 * 1024
MAX_PDF_EDIT_REQUEST = 64 * 1024
PDF_SESSIONS_KEPT = 8
PDF_SESSION_PATH = re.compile(r"/api/pdf/([a-f0-9]{32})(?:/(page|image|edit|download|source))?")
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


def valid_filename(name, suffix):
    if not isinstance(name, str) or not name.lower().endswith(suffix):
        return False
    try:
        return len(name.encode("utf-8")) <= 240 and not any(
            char in "/\\" or ord(char) < 32 or ord(char) == 127 for char in name)
    except UnicodeEncodeError:
        return False


def stage_tex_source(scratch, name, content, resource_dir=None):
    inputs = scratch / "input"
    inputs.mkdir()
    staged = inputs / name
    staged.write_bytes(content)
    if resource_dir is not None:
        for resource in resource_dir.iterdir():
            if resource.name.startswith(".") or resource.name == name:
                continue
            (inputs / resource.name).symlink_to(resource, target_is_directory=resource.is_dir())
    return staged


@dataclass
class Preview:
    folder: Path
    pages: int
    readers: int = 0
    render_lock: threading.Lock = field(default_factory=threading.Lock)


class PdfSession:
    def __init__(self, data, name, source_text="", document=None, resource_dir=None):
        self.pdf = PdfDocument(data, name)
        self.text = source_text
        self.document = document
        self.resource_dir = resource_dir
        self.fine_edited = False

    def info(self):
        return {**self.pdf.info(), "fineEdited": self.fine_edited}

    def source_info(self):
        return {"text": self.text, "version": version(self.text.encode("utf-8")),
                "document": self.document}

    @staticmethod
    def source_bytes(text):
        try:
            raw = text.encode("utf-8")
        except UnicodeEncodeError:
            raise RequestError(400, "LaTeX 源码须使用 UTF-8。") from None
        if len(raw) > MAX_SOURCE:
            raise RequestError(413, "LaTeX 源码超过 4 MiB。")
        return raw

    def attach_source(self, data):
        name, text = data["document"], data["text"]
        if not valid_filename(name, ".tex"):
            raise RequestError(400, "请选择文件名有效的 .tex 源码。")
        if data["pdfVersion"] != self.pdf.info()["version"]:
            raise RequestError(409, "当前 PDF 已更新，请重新选取文件。")
        self.source_bytes(text)
        if self.document is not None:
            raise RequestError(409, "当前 PDF 已加载配套源码。")
        self.document, self.text = name, text
        return self.source_info()

    def compile(self, data, cache, tectonic):
        source = self.source_info()
        info = self.pdf.info()
        if data["version"] != source["version"] or data["pdfVersion"] != info["version"]:
            raise RequestError(409, "此文件已更新。请重新载入后再编译。")
        if self.fine_edited and data.get("replaceFine") is not True:
            raise RequestError(409, "当前 PDF 有精修改动。请确认后再使用 LaTeX 源码重新编译。")
        text = data["text"]
        raw = self.source_bytes(text)
        if not text.strip():
            raise RequestError(422, "请先输入或打开 LaTeX 源码。")
        name = self.document or info["name"][:-4] + ".tex"
        with tempfile.TemporaryDirectory(prefix="pdf-latex-", dir=cache) as work:
            scratch = Path(work)
            stage = stage_tex_source(scratch, name, raw, self.resource_dir)
            try:
                command([tectonic, "--only-cached", "--untrusted", "--outdir", str(scratch),
                         "--", str(stage)], stage.parent, BUILD_TIMEOUT)
                with (scratch / stage.with_suffix(".pdf").name).open("rb") as stream:
                    output = stream.read(MAX_PDF_BYTES + 1)
            except (OSError, RuntimeError) as exc:
                raise RequestError(422, str(exc)) from exc
        if len(output) > MAX_PDF_BYTES:
            raise RequestError(413, "编译结果超过 32 MiB。")
        self.pdf = PdfDocument(output, info["name"])
        self.document, self.text = name, text
        self.fine_edited = False
        return self.source_info()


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
        self.token = secrets.token_urlsafe(32)
        self.pdf_lock = threading.Lock()
        self.pdf_sessions = OrderedDict()
        self.initial_pdf_id = None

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
            state = dict(document=self.source.name, projectId=self.project_id, state=self.state,
                         sourceVersion=self.source_version, pdfVersion=self.pdf_version,
                         buildId=self.build_id, pages=self.pages, error=self.error,
                         pdfEditingAvailable=PDF_AVAILABLE, pdfLatexSourceAvailable=PDF_AVAILABLE)
        with self.pdf_lock:
            initial_pdf = self.pdf_sessions.get(self.initial_pdf_id)
            if initial_pdf is not None:
                state["initialPdf"] = {"id": self.initial_pdf_id, **initial_pdf.info()}
        return state

    def build(self, generation, digest, snapshot):
        with tempfile.TemporaryDirectory(prefix="compile-", dir=self.cache) as work:
            scratch = Path(work)
            staged = stage_tex_source(scratch, self.source.name, snapshot, self.project)
            command([self.tools["tectonic"], "--only-cached", "--untrusted",
                     "--outdir", str(scratch), "--", str(staged)], staged.parent, BUILD_TIMEOUT)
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
                self.prune_previews()

    def pdf_pages(self, pdf):
        info = command([self.tools["pdfinfo"], str(pdf)], pdf.parent, 12)
        match = re.search(r"(?m)^Pages:\s*([1-9][0-9]*)\s*$", info)
        if not match:
            raise RuntimeError("The PDF has no pages.")
        return int(match[1])

    def compiled_source_for(self, data):
        with self.lock:
            with contextlib.suppress(OSError, UnicodeError):
                raw, revision, _ = self.observe()
                if revision == self.pdf_version and self.build_id:
                    output = self.previews[self.build_id].folder / "document.pdf"
                    if output.stat().st_size == len(data) and output.read_bytes() == data:
                        return raw.decode("utf-8"), self.source.name, self.project
        return "", None, None

    def open_pdf(self, data, name, initial=False, match_source=True):
        if not PDF_AVAILABLE:
            raise RequestError(501, "打开 PDF 需要安装 PyMuPDF。")
        if not valid_filename(name, ".pdf"):
            raise RequestError(400, "请选择文件名有效的 PDF。")
        source = self.compiled_source_for(data) if match_source else ()
        with self.pdf_lock:
            session = PdfSession(data, name, *source)
            session_id = secrets.token_hex(16)
            self.pdf_sessions[session_id] = session
            if initial:
                self.initial_pdf_id = session_id
            while len(self.pdf_sessions) > PDF_SESSIONS_KEPT:
                oldest = next(key for key in self.pdf_sessions if key != self.initial_pdf_id)
                self.pdf_sessions.pop(oldest)
            return {"id": session_id, **session.info()}

    @contextlib.contextmanager
    def pdf_session(self, session_id):
        # MuPDF operations share a lock even when requests address different files.
        with self.pdf_lock:
            session = self.pdf_sessions.get(session_id)
            if session is None:
                raise RequestError(404, "这个 PDF 编辑会话已结束，请重新打开文件。")
            self.pdf_sessions.move_to_end(session_id)
            yield session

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

    def prune_previews(self):
        for preview_id in list(self.previews)[:-PREVIEWS_KEPT]:
            record = self.previews[preview_id]
            if record.readers == 0:
                self.previews.pop(preview_id)
                shutil.rmtree(record.folder, ignore_errors=True)

    def preview(self, preview_id, page=None):
        with self.lock:
            record = self.previews.get(preview_id or self.build_id)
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
                self.prune_previews()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body, media, disposition=None):
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if disposition is not None:
            self.send_header("Content-Disposition", disposition)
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

    def read_json(self, maximum=MAX_REQUEST):
        data = self.read_body("application/json", maximum)
        try:
            obj = json.loads(data)
        except ValueError:
            raise RequestError(400, "Invalid JSON.") from None
        if not isinstance(obj, dict):
            raise RequestError(400, "Expected a JSON object.")
        return obj

    def read_post(self, maximum=MAX_REQUEST):
        obj = self.read_json(maximum)
        if not isinstance(obj.get("version"), str):
            raise RequestError(400, "A source version is required.")
        return obj

    def pdf_request(self, editor, host, route, query, post):
        session_id, action = route.groups()
        if (post and action not in {"edit", "source"}) or (not post and action == "edit"):
            raise RequestError(405, "This method is not available for that PDF operation.")
        if post:
            self.require_token(host, editor.token)
            if action == "source":
                data = self.read_json()
                if not isinstance(data.get("text"), str) or not isinstance(data.get("pdfVersion"), str):
                    raise RequestError(400, "LaTeX source and an output revision are required.")
                with editor.pdf_session(session_id) as session:
                    if data.get("document") is not None and data.get("version") is None:
                        source = session.attach_source(data)
                    elif isinstance(data.get("version"), str):
                        source = session.compile(data, editor.cache, editor.tools["tectonic"])
                    else:
                        raise RequestError(400, "A source version is required.")
                    result = {"source": source, "pdf": {"id": session_id, **session.info()}}
                return self.json(200, result)
            data = self.read_post(MAX_PDF_EDIT_REQUEST)
            if (type(data.get("page")) is not int or not isinstance(data.get("item"), str)
                    or not isinstance(data.get("text"), str)):
                raise RequestError(400, "Choose a page and text to edit.")
            with editor.pdf_session(session_id) as session:
                result = session.pdf.edit(data["page"], data["item"], data["text"], data["version"])
                session.fine_edited |= result["version"] != data["version"]
                result = session.info()
            return self.json(200, {"id": session_id, **result})

        revision = query.get("v", [""])[0]
        with editor.pdf_session(session_id) as session:
            if action is None:
                result = session.info()
            elif action == "source":
                result = session.source_info()
            elif action == "download":
                result = session.pdf.download(revision)
                name = session.info()["name"][:-4] + "_编辑版.pdf"
            else:
                try:
                    page = int(query.get("n", ["1"])[0])
                except ValueError:
                    raise RequestError(400, "Invalid page number.") from None
                result = (session.pdf.page(page, revision) if action == "page"
                          else session.pdf.image(page, revision))

        if action == "image":
            return self.reply(200, result, "image/png")
        if action == "download":
            disposition = f"attachment; filename=edited.pdf; filename*=UTF-8''{quote(name, safe='')}"
            return self.reply(200, result, "application/pdf", disposition)
        if action in {"page", "source"}:
            return self.json(200, result)
        return self.json(200, {"id": session_id, **result})

    def process(self, post):
        port = self.server.server_port
        host = self.headers.get("Host", "")
        if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            raise RequestError(403, "Invalid localhost address.")
        path = urlsplit(self.path)
        if path.scheme or path.netloc:
            raise RequestError(400, "Invalid path.")
        editor = self.server.editor
        pdf_route = PDF_SESSION_PATH.fullmatch(path.path)
        if pdf_route is not None:
            return self.pdf_request(editor, host, pdf_route, parse_qs(path.query), post)
        if post:
            if path.path not in {"/api/source", "/api/compile", "/api/pdf/open"}:
                raise RequestError(404, "Not found.")
            self.require_token(host, editor.token)
            if path.path == "/api/pdf/open":
                data = self.read_body("application/pdf", MAX_PDF_BYTES)
                try:
                    name = unquote(self.headers.get("X-PDF-Filename", "document.pdf"), errors="strict")
                except UnicodeDecodeError:
                    raise RequestError(400, "Invalid PDF filename.") from None
                match_source = self.headers.get("X-PDF-With-Tex") != "1"
                return self.json(200, editor.open_pdf(data, name, match_source=match_source))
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
        if path.path in {"/api/page", "/preview.pdf"}:
            query = parse_qs(path.query)
            page = None
            if path.path == "/api/page":
                try:
                    page = int(query.get("n", ["1"])[0])
                except ValueError:
                    raise RequestError(400, "Invalid page number.") from None
            body, media = editor.preview(query.get("v", [""])[0], page)
            return self.reply(200, body, media)
        raise RequestError(404, "Not found.")

    def dispatch(self, post=False):
        try:
            self.process(post)
        except (RequestError, PdfError) as exc:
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
    parser.add_argument("--pdf", type=Path, help="select this PDF on the home page at startup")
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
        if args.pdf is not None:
            try:
                if not args.pdf.is_file():
                    raise RequestError(400, "Expected an existing PDF file.")
                with args.pdf.open("rb") as stream:
                    original_pdf = stream.read(MAX_PDF_BYTES + 1)
                if len(original_pdf) > MAX_PDF_BYTES:
                    raise RequestError(413, "PDF exceeds 32 MiB.")
                editor.open_pdf(original_pdf, args.pdf.name, initial=True)
            except (OSError, RequestError, PdfError) as exc:
                parser.error(f"Could not open the PDF: {exc}")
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
