# Fist KB

**Simple, local memory for long-running agents.**

Fist KB helps agents remember the decisions, facts and context that matter across sessions. It focuses on a simple job: keeping useful knowledge organised and making it easy to find when it is needed. Knowledge lives in readable local files, with a small set of tools for saving, finding and updating it.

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

For a project that should carry its own copy, with nothing installed globally. Works on Windows, macOS and Linux, for Claude Code and Codex. Run in a terminal, in the project folder:

```text
# macOS / Linux
curl -LsSf https://raw.githubusercontent.com/lordfist/Fist.KBSkill/main/install.sh | sh

# Windows (PowerShell)
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/lordfist/Fist.KBSkill/main/install.ps1)))
```

From a checkout, run `sh install.sh /path/to/project` or `install.ps1 C:\path\to\project` instead. The installer uses Python 3.11+ if one is available; otherwise it prepares a private Python with uv inside the project.

It adds `.fist-kb/` (the package and a `fist-kb` command), the two skills in `.claude/skills/` and `.agents/skills/`, and the session-start hook in `.claude/settings.local.json` and `.codex/hooks.json`, keeping any settings already there. Agents use the KB through the command line (`sh .fist-kb/fist-kb read -`, or `.fist-kb\fist-kb.cmd` on Windows), so no MCP server, virtual environment or network is needed. Add `--with-mcp` for the MCP tools as well, `--dry-run` to preview, and `--uninstall` to remove everything the installer added; the KB itself is always kept. Re-run the installer to upgrade. Then [choose your KB folder](#choose-your-kb-folder); Codex also needs the project trusted and the hook reviewed in `/hooks`.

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
- **Makes changes checkable:** each update is saved in one step and echoed back, replaced values stay in the record's history, and revision checks catch conflicting changes. An optional preview is available.
- **Fits your workflow:** Claude Code and Codex plugins, plus a Python API and command-line interface.

No model dependency or vector database is required. Agents explicitly choose what to record; conversations are not automatically captured.

## Your knowledge, your files

Each project remembers its chosen KB in a small `.fist-kb.json` file. Different projects can use different knowledge bases, and the data stays separate from plugin installations and caches.

Records are stored locally as JSON and JSONL. They can be inspected, backed up and kept alongside your project. Keep private knowledge out of public repositories.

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

The plugin launcher (`scripts/launch.py`) is plain Python started through uv on every platform. The folder picker uses tkinter when a desktop session is available; otherwise give the folder in chat. See [validation](VALIDATION.md) for the scope of testing.

[Usage and data format](docs/USAGE.md) · [Client integration](docs/INTEGRATIONS.md)

## Licence

Fist KB is [MIT licensed](LICENSE).
