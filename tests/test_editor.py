import io
import json
import shutil
import tempfile
import unittest
from email.message import Message
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from editor import PDF_AVAILABLE, Editor, Handler, RequestError
from pdf_document import PdfError

if PDF_AVAILABLE:
    import fitz


class EditorTest(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        root = Path(sandbox.name)
        project = root / "project"
        project.mkdir()
        self.source = project / "paper.tex"
        self.source.write_text("A", encoding="utf-8")
        cache = root / "cache"
        cache.mkdir()
        programs = {name: name for name in ("tectonic", "pdfinfo", "pdftoppm")}
        self.editor = Editor(self.source, cache, programs)

    @staticmethod
    def fake_command(args, cwd, timeout):
        if args[0] == "tectonic":
            source = Path(args[-1])
            output = Path(args[args.index("--outdir") + 1])
            (output / source.with_suffix(".pdf").name).write_bytes(source.read_bytes())
        elif args[0] == "pdfinfo":
            return "Pages: 1\n"
        elif args[0] == "pdftoppm":
            Path(args[-1]).with_suffix(".png").write_bytes(Path(args[-2]).read_bytes())
        return ""

    def build(self):
        text, digest, _ = self.editor.observe()
        with patch("editor.command", side_effect=self.fake_command):
            self.editor.build(self.editor.generation, digest, text)
        return self.editor.status()

    def test_undo_and_forced_rebuild_publish_distinct_preview_versions(self):
        a = self.build()
        self.editor.save("B", a["sourceVersion"])
        b = self.build()
        self.editor.save("A", b["sourceVersion"])
        undo = self.build()
        for state, expected in [(a, b"A"), (b, b"B"), (undo, b"A")]:
            with patch("editor.command", side_effect=self.fake_command):
                self.assertEqual(self.editor.preview(state["buildId"], 1), (expected, "image/png"))
            self.assertEqual(self.editor.preview(state["buildId"]), (expected, "application/pdf"))
        self.assertEqual(a["pdfVersion"], undo["pdfVersion"])
        self.assertEqual(len({x["buildId"] for x in (a, b, undo)}), 3)
        self.editor.request_build(undo["sourceVersion"], force=True)
        again = self.build()
        self.assertNotEqual(again["buildId"], undo["buildId"])

    def test_old_build_does_not_publish_after_a_source_change(self):
        first = self.build()
        self.editor.save("B", first["sourceVersion"])
        snapshot, digest, _ = self.editor.observe()
        generation = self.editor.generation

        def edit_during_build(args, cwd, timeout):
            if args[0] == "tectonic":
                self.source.write_text("C", encoding="utf-8")
            return self.fake_command(args, cwd, timeout)

        with patch("editor.command", side_effect=edit_during_build):
            self.editor.build(generation, digest, snapshot)
        status = self.editor.status()
        self.assertEqual(status["state"], "building")
        self.assertEqual(status["buildId"], first["buildId"])
        self.assertNotEqual(status["sourceVersion"], status["pdfVersion"])
        self.assertEqual(self.build()["state"], "ready")

    def test_stale_save_is_rejected_without_overwriting_the_disk_edit(self):
        _, version, _ = self.editor.observe()
        self.source.write_text("External change", encoding="utf-8")
        with self.assertRaises(RequestError) as caught:
            self.editor.save("Browser draft", version)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.source.read_text(encoding="utf-8"), "External change")

    @staticmethod
    def sample_pdf(title):
        with fitz.open() as document:
            page = document.new_page()
            page.insert_text((28, 36), title, fontsize=14)
            page.insert_text((210, 36), "Keep this", fontsize=14)
            return document.tobytes()

    @staticmethod
    def sample_tex(title):
        return (
            r"\documentclass{article}" "\n" r"\begin{document}" "\n"
            f"{title}\n\nKeep this\n" r"\end{document}" "\n"
        )

    def attach_sample_source(self, session, pdf_version, title="Education"):
        text = self.sample_tex(title)
        session.attach_source({"document": "original.tex", "text": text, "pdfVersion": pdf_version})
        source = session.source_info()
        self.assertEqual(source["document"], "original.tex")
        self.assertEqual(source["text"], text)
        return source

    def pdf_post(self, session_id, action, data):
        handler = object.__new__(Handler)
        handler.server = SimpleNamespace(server_port=18765, editor=self.editor)
        handler.path = f"/api/pdf/{session_id}/{action}"
        payload = json.dumps(data).encode()
        handler.rfile = io.BytesIO(payload)
        handler.headers = Message()
        handler.headers["Host"] = "127.0.0.1:18765"
        handler.headers["Origin"] = "http://127.0.0.1:18765"
        handler.headers["X-Editor-Token"] = self.editor.token
        handler.headers["Content-Type"] = "application/json"
        handler.headers["Content-Length"] = str(len(payload))
        return handler.process(post=True)

    @unittest.skipUnless(PDF_AVAILABLE, "PyMuPDF is optional")
    def test_selecting_a_different_pdf_changes_the_session_without_touching_tex(self):
        first_pdf = self.sample_pdf("Old file")
        second_pdf = self.sample_pdf("Education")
        live = self.build()
        first = self.editor.open_pdf(first_pdf, "first.pdf")
        second = self.editor.open_pdf(second_pdf, "原始 简历.pdf")
        self.assertNotEqual(first["id"], second["id"])
        with self.editor.pdf_session(first["id"]) as session:
            with self.assertRaises(RequestError) as caught:
                session.attach_source({"document": "original.tex", "text": "A", "pdfVersion": "stale"})
            self.assertEqual(caught.exception.status, 409)
            self.assertIsNone(session.source_info()["document"])
            paired = self.attach_sample_source(session, first["version"], "Original source for first PDF")
            self.assertEqual(session.pdf.download(first["version"]), first_pdf)
        with self.editor.pdf_session(second["id"]) as session:
            self.assertEqual(session.source_info(), {
                "text": "", "document": None, "version": sha256(b"").hexdigest(),
            })
            document = session.pdf
            self.assertEqual(document.download(second["version"]), second_pdf)
            page = document.page(1, second["version"])
            item = next(item for item in page["items"] if item["text"] == "Education")
            updated = document.edit(1, item["id"], "Coursework", second["version"])
            with self.assertRaises(PdfError) as caught:
                document.download(second["version"])
            self.assertEqual(caught.exception.status, 409)
            with fitz.open(stream=document.download(updated["version"]), filetype="pdf") as result:
                self.assertIn("Coursework", result[0].get_text())
                self.assertIn("Keep this", result[0].get_text())
                self.assertNotIn("Education", result[0].get_text())
        with self.editor.pdf_session(first["id"]) as session:
            self.assertEqual(session.source_info(), paired)
            self.assertEqual(session.pdf.download(first["version"]), first_pdf)
        self.assertEqual(self.editor.status(), live)
        self.assertEqual(self.source.read_text(encoding="utf-8"), "A")

    @unittest.skipUnless(PDF_AVAILABLE, "PyMuPDF is optional")
    def test_opening_current_build_reuses_only_its_matching_tex(self):
        original = self.sample_pdf("Known compiled output")
        text = self.sample_tex("Known compiled output")
        self.source.write_text(text, encoding="utf-8")

        def render_original(args, cwd, timeout):
            if args[0] == "tectonic":
                output_dir = Path(args[args.index("--outdir") + 1])
                output_dir.joinpath(self.source.with_suffix(".pdf").name).write_bytes(original)
                return ""
            return self.fake_command(args, cwd, timeout)

        snapshot, digest, _ = self.editor.observe()
        with patch("editor.command", side_effect=render_original):
            self.editor.build(self.editor.generation, digest, snapshot)

        opened = self.editor.open_pdf(original, "downloaded.pdf")
        with self.editor.pdf_session(opened["id"]) as session:
            self.assertEqual(session.source_info()["document"], self.source.name)
            self.assertEqual(session.source_info()["text"], text)
            self.assertEqual(session.pdf.download(opened["version"]), original)

        self.source.write_text(self.sample_tex("Different source revision"), encoding="utf-8")
        reopened = self.editor.open_pdf(original, "downloaded.pdf")
        with self.editor.pdf_session(reopened["id"]) as session:
            self.assertIsNone(session.source_info()["document"])
            self.assertEqual(session.source_info()["text"], "")

    @unittest.skipUnless(PDF_AVAILABLE and shutil.which("tectonic"), "PyMuPDF and Tectonic are optional")
    def test_paired_latex_compiles_to_a_new_pdf_revision(self):
        original = self.sample_pdf("Education")
        opened = self.editor.open_pdf(original, "resume.pdf")
        with self.editor.pdf_session(opened["id"]) as session:
            source = self.attach_sample_source(session, opened["version"])
            self.assertEqual(session.pdf.download(opened["version"]), original)
            text = self.sample_tex("Coursework")
            compiled = session.compile(
                {"text": text, "version": source["version"], "pdfVersion": opened["version"]},
                self.editor.cache, shutil.which("tectonic"),
            )
            latest = session.info()
            self.assertEqual(compiled["text"], text)
            self.assertNotEqual(compiled["version"], source["version"])
            self.assertNotEqual(latest["version"], opened["version"])
            with fitz.open(stream=session.pdf.download(latest["version"]), filetype="pdf") as result:
                updated = result[0].get_text()
                self.assertIn("Coursework", updated)
                self.assertIn("Keep this", updated)
                self.assertNotIn("Education", updated)
        self.assertEqual(self.source.read_text(encoding="utf-8"), "A")

    @unittest.skipUnless(PDF_AVAILABLE, "PyMuPDF is optional")
    def test_opening_image_only_pdf_preserves_preview_without_source(self):
        with fitz.open(stream=self.sample_pdf("Raster text"), filetype="pdf") as text_document:
            image = text_document[0].get_pixmap()
        with fitz.open() as document:
            page = document.new_page()
            page.insert_image(page.rect, pixmap=image)
            scanned = document.tobytes()
        opened = self.editor.open_pdf(scanned, "scan.pdf")
        with self.editor.pdf_session(opened["id"]) as session:
            self.assertIsNone(session.source_info()["document"])
            self.assertEqual(session.source_info()["text"], "")
            self.assertEqual(session.pdf.page(1, opened["version"])["items"], [])
            self.assertTrue(session.pdf.image(1, opened["version"]).startswith(b"\x89PNG"))
            self.assertEqual(session.pdf.download(opened["version"]), scanned)

    @unittest.skipUnless(PDF_AVAILABLE, "PyMuPDF is optional")
    def test_rejected_latex_compile_preserves_existing_source_and_pdf(self):
        original = self.sample_pdf("Education")
        opened = self.editor.open_pdf(original, "resume.pdf")
        with self.editor.pdf_session(opened["id"]) as session:
            source = self.attach_sample_source(session, opened["version"])
            data = {"text": source["text"] + "\n% edit", "version": source["version"],
                    "pdfVersion": opened["version"]}
            with patch("editor.command", side_effect=RuntimeError("Compile failed.")) as compile_pdf:
                with self.assertRaises(RequestError) as caught:
                    session.compile({**data, "pdfVersion": "stale"}, self.editor.cache, "tectonic")
                self.assertEqual(caught.exception.status, 409)
                compile_pdf.assert_not_called()
                with self.assertRaises(RequestError) as caught:
                    session.compile(data, self.editor.cache, "tectonic")
                self.assertEqual(caught.exception.status, 422)
                self.assertIn("Compile failed.", str(caught.exception))
            self.assertEqual(session.source_info(), source)
            self.assertEqual(session.pdf.download(opened["version"]), original)

    @unittest.skipUnless(PDF_AVAILABLE, "PyMuPDF is optional")
    def test_recompiling_after_fine_edit_requires_confirmation(self):
        original = self.sample_pdf("Education")
        opened = self.editor.open_pdf(original, "resume.pdf")
        with self.editor.pdf_session(opened["id"]) as session:
            source = self.attach_sample_source(session, opened["version"])
            page = session.pdf.page(1, opened["version"])
            item = next(item for item in page["items"] if item["text"] == "Education")
        with patch.object(Handler, "json") as response:
            self.pdf_post(opened["id"], "edit", {"version": opened["version"], "page": 1,
                                                "item": item["id"], "text": "Coursework"})
            response.assert_called_once()
            edited = response.call_args.args[1]
        self.assertTrue(edited["fineEdited"])
        with self.editor.pdf_session(opened["id"]) as session:
            data = {"text": source["text"], "version": source["version"], "pdfVersion": edited["version"]}
            fine_output = session.pdf.download(edited["version"])
            self.assertNotEqual(fine_output, original)
            def render_original(args, cwd, timeout):
                output_dir = Path(args[args.index("--outdir") + 1])
                output_dir.joinpath(Path(args[-1]).with_suffix(".pdf").name).write_bytes(original)

            with patch("editor.command", side_effect=render_original) as compile_pdf:
                with self.assertRaises(RequestError) as caught:
                    session.compile(data, self.editor.cache, "tectonic")
                self.assertEqual(caught.exception.status, 409)
                compile_pdf.assert_not_called()
                self.assertEqual(session.pdf.download(edited["version"]), fine_output)
                self.assertEqual(session.source_info(), source)
                self.assertEqual(session.compile({**data, "replaceFine": True}, self.editor.cache, "tectonic"), source)
            self.assertFalse(session.info()["fineEdited"])
            self.assertEqual(session.pdf.download(opened["version"]), original)

    def test_pdf_upload_and_edit_require_the_same_origin_token(self):
        handler = object.__new__(Handler)
        handler.server = SimpleNamespace(server_port=18765, editor=self.editor)
        handler.headers = Message()
        handler.headers["Host"] = "127.0.0.1:18765"
        handler.json = Mock()
        for path in ("/api/pdf/open", f"/api/pdf/{'a' * 32}/edit", f"/api/pdf/{'a' * 32}/source"):
            handler.path = path
            with self.assertRaises(RequestError) as caught:
                handler.process(post=True)
            self.assertEqual(caught.exception.status, 403)

    @unittest.skipUnless(PDF_AVAILABLE, "PyMuPDF is optional")
    def test_pdf_edit_rejects_invalid_input_without_mutating_the_session(self):
        original = self.sample_pdf("Education")
        with self.assertRaises(RequestError) as caught:
            self.editor.open_pdf(original, "../../main.pdf")
        self.assertEqual(caught.exception.status, 400)
        opened = self.editor.open_pdf(original, "resume.pdf")
        with self.assertRaises(RequestError) as caught:
            self.pdf_post(opened["id"], "edit", {"version": opened["version"], "page": True,
                                                "item": "0", "text": "New"})
        self.assertEqual(caught.exception.status, 400)
        with self.editor.pdf_session(opened["id"]) as session:
            document = session.pdf
            item = document.page(1, opened["version"])["items"][0]
            with self.assertRaises(PdfError):
                document.edit(1, item["id"], "First line\nSecond line", opened["version"])
            self.assertEqual(document.download(opened["version"]), original)


if __name__ == "__main__":
    unittest.main()
