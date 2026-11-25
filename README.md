# Codex LaTeX Editor

A local LaTeX source editor with automatic PDF preview. Open it alongside a Codex conversation to edit a project together while keeping a PDF reference at hand.

在 Codex 对话旁修改同一份 LaTeX 源码，保存后自动编译，可以单独查看参考 PDF。工具在本机运行，源码和参考文件都留在本机。

## Quick start

The server runs on macOS or Linux. You need Python 3.10 or later, Tectonic, and Poppler on your `PATH`. On macOS, install them with Homebrew if needed.

```sh
brew install python tectonic poppler
```

Clone the repository and start the editor with the sample project on a free loopback port.

```sh
git clone https://github.com/jinming4869/codex-latex-editor.git
cd codex-latex-editor
python3 editor.py --project examples/basic --port 18764
```

Open the printed URL in your browser, or add `--open` to launch your default browser. In Codex desktop, ask Codex to open that URL in its in-app browser beside the conversation. Keep the terminal running while you edit. To use your own project, point `--project` at the folder that contains its main TeX file and pass the filename to `--main`.

```sh
python3 editor.py --project "/absolute/path/to/project" --main main.tex --port 18764
```

The first build requires the LaTeX packages for your document to be present in Tectonic's local cache. If the editor reports a missing package or bundle, run the following once from the TeX project root with network access, then retry compilation in the editor. The temporary output directory protects any existing PDF export. For a different main file, use its relative path in that command. Documents that depend on a particular system font also need that font installed or included in the project.

```sh
bootstrap_dir=$(mktemp -d)
tectonic --untrusted --outdir "$bootstrap_dir" main.tex
```

## Editing and export

1. Edit the source in the left pane or ask Codex to edit the same saved file on disk. The editor saves after a short typing pause and starts a background build after the save. Use **Save & Compile** or `Cmd/Ctrl+S` to save immediately.
2. The right pane labels the preview while a build is running. It keeps the last successful PDF visible during compilation. If the build fails, inspect the error, fix the source, and save again. If you changed an included file, figure, or bibliography, click **Save & Compile** to rebuild with the new dependency.
3. Open or download the PDF from the right pane. Check the preview status before exporting if the latest build is still running or failed.
4. Use **Reference PDF** to open an existing local PDF for comparison. The editor renders it locally in the Codex pane. References are limited to 32 MiB and are kept in temporary local storage for the session. To make its revisions editable, update the LaTeX source with the matching `.tex` file or apply the intended changes to the project.
5. If another edit lands on disk while your browser has a draft, the editor surfaces the conflict. Review or download the draft before loading the disk version, then merge the two edits.

The sample uses a single `main.tex`. Existing projects can use local sections, bibliographies, figures, and fonts. The editor writes the selected main file, so edits to supporting files belong in your regular editor or Codex. Run the tool with a project that you trust. It binds to loopback and is intended for individual local use.

## What changed after the original workflow

| 使用中遇到的问题 | 现在的行为 |
| --- | --- |
| 替换 PDF 时，旧图像可能继续显示，源码栏也仍是旧稿。 | 参考 PDF 在独立视图加载。实时预览来自当前项目，编译结果用独立版本标识刷新。 |
| 保存后看不出是在等待、编译、还是显示上一版。 | 源码保存和 PDF 编译各有状态。编译中或失败时，上次成功的预览仍可查阅，界面标明它的版本状态。 |
| 反复切回同一份文字时，旧页面图像可能被当成新结果。 | 每次成功编译发布新的预览版本，即使源码内容曾经出现过。 |
| Codex 写入磁盘时，浏览器里的草稿可能与磁盘竞争。 | 保存检查磁盘版本，发生冲突时保留草稿，方便核对和合并。 |

## Optional Codex skill

The included [Codex skill](skills/codex-latex-editor/SKILL.md) teaches Codex how to launch a project in this tool, check the build, and work with a reference PDF. To make it available to a particular workspace, link the skill folder into that workspace's `.agents/skills/` directory.

```sh
mkdir -p .agents/skills
ln -s "/absolute/path/to/codex-latex-editor/skills/codex-latex-editor" .agents/skills/codex-latex-editor
```

In that workspace, invoke `$codex-latex-editor` and give Codex your project path. You can also use the editor directly with the quick-start command.

## Development

Run the regression tests from the repository root.

```sh
python3 -m unittest discover -s tests -v
```

[MIT license](LICENSE)
