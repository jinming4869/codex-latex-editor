import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from editor import Editor, RequestError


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

    def test_replacing_reference_keeps_the_live_build(self):
        live = self.build()
        with patch("editor.command", side_effect=self.fake_command):
            first = self.editor.add_reference(b"%PDF-original")
            second = self.editor.add_reference(b"%PDF-replacement")
            self.assertEqual(self.editor.preview(first["referenceId"], 1, reference=True)[0], b"%PDF-original")
            self.assertEqual(self.editor.preview(second["referenceId"], 1, reference=True)[0], b"%PDF-replacement")
        self.assertNotEqual(first["referenceId"], second["referenceId"])
        self.assertEqual(self.editor.status(), live)
        self.assertEqual(self.source.read_text(encoding="utf-8"), "A")

    def test_stale_save_is_rejected_without_overwriting_the_disk_edit(self):
        _, version, _ = self.editor.observe()
        self.source.write_text("External change", encoding="utf-8")
        with self.assertRaises(RequestError) as caught:
            self.editor.save("Browser draft", version)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.source.read_text(encoding="utf-8"), "External change")


if __name__ == "__main__":
    unittest.main()
