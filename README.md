# Fist KB

**Simple, local memory for long-running agents.**

Fist KB helps agents remember the decisions, facts and context that matter across sessions. It focuses on a simple job: keeping useful knowledge organised and making it easy to find when it is needed. Knowledge lives in readable local files, with a small set of tools for saving, finding and updating it.

## What's new in 0.4.5

- **Your KB stays whole.** Earlier versions could leave a KB unusable when another program had one of its files open during a write on Windows, or when a saved text contained an invisible line separator. Both are fixed, and [`admin recover`](docs/USAGE.md#outcomes-and-recovery) can repair a KB after an interrupted write.
- **Saving is easier for agents.** `kb_write` takes simple calls with plain values, such as `do: log`, and a refused call says what to send instead.
- **Prepared evidence is safer and more accurate:** better redaction, text encodings and spreadsheet statistics. Evidence that you prepared earlier keeps its old text until you [upgrade it](docs/EVIDENCE.md#prepare-and-retrieve-registered-evidence).

Existing 0.4.x KBs can be used directly, so upgrading is recommended for everyone. **Upgrading the plugin from 0.4.1 or earlier requires `uv` on your client’s PATH.** [Changelog](CHANGELOG.md)

## Install as a plugin

Install once and the plugin is available in every project. Requires Git, [uv](https://docs.astral.sh/uv/getting-started/installation/) on PATH, and Claude Code or the Codex CLI. First launch needs internet access to prepare the private Python runtime and dependencies through uv.

### Claude Code

Run these commands inside Claude Code:

```text
/plugin marketplace add lordfist/Fist.KBSkill
/plugin install fist-kb@fist-kb-local
```

Choose the installation scope when prompted.

### Codex

Run these commands in a terminal:

```text
codex plugin marketplace add lordfist/Fist.KBSkill
codex plugin add fist-kb@fist-kb-local
```

## Or install into one project

Run the command for your platform in the project folder. This installs the CLI, skills and session hooks for Claude Code and Codex.

```text
# macOS / Linux
curl -LsSf https://raw.githubusercontent.com/lordfist/Fist.KBSkill/main/install.sh | sh

# Windows (PowerShell)
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/lordfist/Fist.KBSkill/main/install.ps1)))
```

From a checkout, run `sh install.sh /path/to/project` or `.\install.ps1 C:\path\to\project`. The installer uses Python 3.11+ if one is available; otherwise it prepares a private Python with uv inside the project.

Use `sh .fist-kb/fist-kb read` or `.\.fist-kb\fist-kb.cmd read` on Windows once you have chosen your KB folder. Add `--with-mcp` to the installer for an MCP server, or `--with-viewer` for the [KB viewer](#kb-viewer) once a KB is selected. Codex requires project trust and hook review in `/hooks`.

To preview, run the installer from a checkout with Python 3.11+ and `--dry-run`. Reinstall checks the files it owns. An edited skill or conflicting file is preserved and reported. `--uninstall` removes managed files and settings, keeping your knowledge, edits, backups and any downloaded runtime cache. [Installer options](docs/INTEGRATIONS.md#install-into-one-project)

## Choose your KB folder

Start a new chat in your project, reloading the client if prompted, and ask:

> Set up Fist KB for this project.

Choose a new or existing KB and select its folder. Setup validates the selection, loads the memory workflow and remembers the folder. You can also enable project memory so future sessions receive the startup/recovery instructions.

For project-file evidence, choose your project folder as the parent of `KnowledgeBase`. For an existing KB, choose `KnowledgeBase` itself or its parent. See the [integration guide](docs/INTEGRATIONS.md) for other storage choices and local-checkout installation.

The session-start hook loads the selected KB's orientation (its core and current task) at startup and after compaction; Codex asks you to review and trust the hook first.

**Upgrading from 0.3.x:** version 0.4.0 stores knowledge in a new layout. Setup offers a one-time migration of an existing KB into a new sibling folder and keeps the old folder unchanged. See [upgrading a KB](docs/USAGE.md#upgrade-a-kb-from-fist-kb-03x).

## What it does

- **Keeps useful context:** decisions, findings, corrections and the evidence behind them.
- **Finds the right detail:** topic routes, keyword search and individual record lookups, paged so large results never fail.
- **Preserves distinctions:** facts, claims and recommendations retain their sources and uncertainty.
- **Makes changes checkable:** each update is saved completely or not at all and echoed back, replaced values stay in the record's history, and revision checks catch conflicting changes. An optional preview is available.
- **Fits your workflow:** Claude Code and Codex plugins, plus a Python API and command-line interface.

No model dependency or vector database is required. Agents explicitly choose what to record; conversations are not automatically captured.

## Your knowledge, your files

Each project remembers its chosen KB in a small `.fist-kb.json` file. Different projects can use different knowledge bases, and the data stays separate from plugin installations and caches.

Records are local JSON and JSONL files you can inspect and back up. In a Git working tree, the per-project installer puts the selected KB and machine-specific files in Git’s local exclusions. Use `--share-kb` to allow intentional versioning of the selected knowledge, or `--private-kb` to restore the private default. Git continues to track files already in its index. Marketplace-only and standalone CLI users manage their own Git exclusions.

### KB viewer

To browse a KB yourself, turn on the optional read-only viewer: ask the agent during setup, or run the command for your installation:

```text
# Per-project install, in the project folder (Windows: .\.fist-kb\fist-kb.cmd admin viewer install)
sh .fist-kb/fist-kb admin viewer install

# Plugin install, which has no fist-kb command of its own
uvx --from git+https://github.com/lordfist/Fist.KBSkill fist-kb --kb /absolute/path/to/KnowledgeBase admin viewer install
```

This adds the page, a small local server and a launcher for your system to the KnowledgeBase folder. Double-click `KnowledgeBase/open-kb-viewer.cmd` on Windows, or run `sh KnowledgeBase/open-kb-viewer.sh` on Linux and macOS: the KB opens in your browser, served to this computer only and read-only, until you close the window or press Ctrl+C. Search by words or IDs, filter by kind, status, creator, topic and date, and follow links, backlinks, log and history, sources (with the prepared text of prepared sources) and past writes. The page reads the KB files themselves, so a reload always shows the latest revision. `admin viewer remove` turns it off.

## CLI and development

From a source checkout, with Python 3.11+ and [uv](https://docs.astral.sh/uv/) available:

```text
uv run --locked fist-kb init /absolute/existing/project
uv run --locked fist-kb --kb /absolute/existing/project/KnowledgeBase read
```

Run tests or build release packages:

```text
uv run --locked python -m unittest discover -s tests -v
uv run --locked python scripts/build_release.py
```

The plugin launcher uses Python and uv. When tkinter is available on a desktop, setup can open a folder picker. You can also give the agent the path directly. Version 0.4.5 was tested on Windows and Ubuntu under WSL. Native macOS testing is pending. [Validation results](VALIDATION.md)

[Usage and data format](docs/USAGE.md) · [Client integration](docs/INTEGRATIONS.md)

## Licence

Fist KB is [MIT licensed](LICENSE).
