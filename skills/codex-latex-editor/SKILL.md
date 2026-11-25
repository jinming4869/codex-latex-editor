---
name: codex-latex-editor
description: Open a local Codex LaTeX Editor session with editable source and a live PDF preview, diagnose its save or compile status, export a compiled PDF, or compare an attachment PDF while working on the matching TeX project.
---

# Codex LaTeX Editor

Read the [repository README](../../README.md) for installation, launch, and controls. The repository is two levels above the resolved skill directory.

## Open and edit

- Identify the user's TeX project and its main file. When the user supplies both a source project and a PDF, use the source for live compilation and open the PDF in the reference view when requested.
- Launch `python3 editor.py --project "/absolute/path/to/project" --main main.tex --port 18764` from the tool's repository. Use an available localhost port. Reuse a running instance when it already serves this project. Keep the process alive for the editing session.
- Show the printed local URL in the Codex in-app browser. If the workspace panel tool is available, open it as a browser target on the right. Verify that the source pane and preview status appear. If the in-app surface is unavailable, give the user the local URL.
- Edit the existing project in place when requested. The browser saves the main file with a version check. If there is an unsaved browser draft, preserve it and resolve differences before writing the same section externally.

## Verify and export

- Use the editor's status display or `GET /api/status`. A current PDF has `state=ready`, a populated `buildId`, and matching `sourceVersion` and `pdfVersion`. A ready status after a source change confirms that the editor observed the save.
- If the user wants a compiled PDF saved to disk, use the PDF download control or fetch `/preview.pdf?v=<buildId>` for the current successful build. Check that the destination exists and contains the expected PDF. Protect user-supplied originals when saving an export.
- A supplied reference PDF shows the document as delivered. For an editable revision, use the matching TeX project or apply the user's scoped changes to the current source, then compile. Never replace files in the live preview cache with an external PDF.
