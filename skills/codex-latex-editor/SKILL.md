---
name: codex-latex-editor
description: Open a local Codex LaTeX Editor session for LaTeX source or direct PDF text editing. Verify editing and export in the active workspace.
---

# Codex LaTeX Editor

Read the [repository README](../../README.md) for installation, launch, and controls. The repository is two levels above the resolved skill directory.

## Open and edit

- For LaTeX editing, identify the user's TeX project and its main file. The landing page shows the source and its compiled preview.
- To open a PDF, use **打开新的 PDF 文件** or start with `--pdf "/absolute/path/to/original.pdf"`. Verify the selected PDF on the right and its actual LaTeX source or an empty pane on the left. A PDF and its existing `.tex` can be selected together. Use **保存并编译 LaTeX** for source edits or **PDF 文字精修** to revise rendered text directly.
- Launch `python3 editor.py --project "/absolute/path/to/project" --main main.tex --port 18764` from the tool's repository. Use an available localhost port. Reuse a running instance when it already serves this project. Keep the process alive for the editing session.
- Show the printed local URL in the Codex in-app browser. If the workspace panel tool is available, open it as a browser target on the right. Verify that the source pane and preview status appear. If the in-app surface is unavailable, give the user the local URL.
- Edit the existing project in place when requested. The browser saves the main file with a version check. If there is an unsaved browser draft, preserve it and resolve differences before writing the same section externally.

## Verify and export

- Use the editor's status display or `GET /api/status`. A current PDF has `state=ready`, a populated `buildId`, and matching `sourceVersion` and `pdfVersion`. A ready status after a source change confirms that the editor observed the save.
- If the user wants a compiled PDF saved to disk, use the PDF download control or fetch `/preview.pdf?v=<buildId>` for the current successful build. Check that the destination exists and contains the expected PDF. Protect user-supplied originals when saving an export.
- In the PDF editor, **下载 PDF** exports a copy with the applied text edits.
