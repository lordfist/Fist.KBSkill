# Client integration

The repository root is the shared plugin for Windows, macOS and Linux. Both marketplace files point to it. The combined ZIP contains both client manifests, Python code, skills and documentation.

## Install into one project

`install.sh` (macOS, Linux) and `install.ps1` (Windows) find Python 3.11+ (`FIST_KB_PYTHON`, then `python3`/`python`, or the `py` launcher) or prepare a private one with uv in `PROJECT/.fist-kb/python`, downloading uv into `PROJECT/.fist-kb/bin` when it is not on PATH. They then run `scripts/install_project.py`, which uses only the standard library. Run from a checkout they use it; piped from GitHub they download `FIST_KB_REPO` (default `lordfist/Fist.KBSkill`) at `FIST_KB_REF` (default `main`). PowerShell is used only by `install.ps1`, never by the installed project.

| Path | Content |
| --- | --- |
| `.fist-kb/fist_kb/`, `.fist-kb/docs/` | Byte-exact package copy (checked against its manifest after every install) and the referenced docs |
| `.fist-kb/run.py`, `.fist-kb/fist-kb`, `.fist-kb/fist-kb.cmd` | Entry point and `sh`/`cmd` wrappers; KB commands get `--project` for this project automatically |
| `.fist-kb/python-path`, `.fist-kb/install.json` | The interpreter used for the install; the installed version and options |
| `.claude/skills/fist-kb*/`, `.agents/skills/fist-kb*/` | The working and setup skills, with a preamble that maps each tool to its command |
| `.claude/settings.local.json` | SessionStart hook (exec form), permission to run reads and to write request files in `.fist-kb/requests/`, and with `--with-mcp` the read tools; `--allow-writes` adds writes (command and MCP tool) |
| `.codex/hooks.json` | SessionStart hook; Codex runs it in a trusted project after review in `/hooks` |
| `.mcp.json`, `.codex/config.toml`, `.fist-kb/venv/` | Only with `--with-mcp`: the MCP server in a private environment (uv or pip, network once) |
| `KnowledgeBase/kb-viewer.html`, `kb-viewer-server.py`, `open-kb-viewer.cmd` (Windows) or `open-kb-viewer.sh` (Linux, macOS) | Only with `--with-viewer` and an already selected KB (otherwise the installer prints the command for after setup): the read-only viewer, part of the KB folder, so `--uninstall` keeps it; `fist-kb admin viewer remove` deletes it |

The installer checks managed payloads and host settings before applying changes. A first install refuses an existing file at a managed destination. Other files in the same folder are preserved. Reinstall uses file hashes in `.fist-kb/install.json` to detect user edits. Move an edited file aside if you want to replace it. Uninstall removes unchanged managed files and the entries the installer added. It keeps edited files, the KB, the selection, backups and reusable runtime caches under `.fist-kb/`. A project with an unrecognized development receipt must move its old installation aside first.

For a detailed preview, run the script from a source checkout with Python 3.11+ and `--dry-run`. If a preview would require downloading source or an interpreter, it stops with an explanation. The normal cold install downloads a private Python.

### Git privacy

Inside a Git worktree the per-project installer adds local patterns to Git’s `info/exclude`. They protect the runtime, selection, selected data directory, and machine-specific settings generated for the enabled hosts. In a project installed this way, setup also protects a newly chosen or migrated store. Local exclusions survive uninstall so remaining knowledge stays private. Git worktrees belonging to the same repository can share those exclusions. Each clone needs its own setup. When adding Git to a project later, rerun the installer.

Use `--share-kb` to remove this installer’s exclusion for the selected data folder. The choice persists on reinstall. Use `--private-kb` to restore it. Existing Git rules still apply. The installer refuses a private KB already tracked by Git and refuses to insert machine paths into tracked host settings. Use a marketplace install if your team tracks its client configuration. No command untracks files or rewrites history.

With the plugin or the CLI alone, setup changes no Git settings. If the chosen KB or `.fist-kb.json` lies in a Git work tree and is neither ignored nor tracked, the setup result carries a `git_note`: the repository's exclude file (normally `.git/info/exclude`) and the exact lines that would keep these files out of commits. The agent passes it on and adds the lines only if the user agrees. The note is only advice: without Git or a repository, or when Git does not answer, setup finishes without it.

## Install from GitHub as a plugin

Requires Git, [uv](https://docs.astral.sh/uv/getting-started/installation/) on PATH and the chosen client. The repository supplies both marketplace manifests; no separate source checkout is needed.

### Claude Code

Run inside Claude Code:

```text
/plugin marketplace add lordfist/Fist.KBSkill
/plugin install fist-kb@fist-kb-local
```

Choose the intended installation scope when prompted. The equivalent shell commands are `claude plugin marketplace add lordfist/Fist.KBSkill` and `claude plugin install fist-kb@fist-kb-local`.

### Codex

Run in a terminal:

```text
codex plugin marketplace add lordfist/Fist.KBSkill
codex plugin add fist-kb@fist-kb-local
```

The marketplace name is `fist-kb-local` for both clients, including when installed from GitHub.

Start a new chat in the intended project, reload the client if prompted, and ask **“Set up Fist KB for this project.”** Both clients start the server and hook through `uv run ... scripts/launch.py`, the same on every platform. If uv is missing, the server cannot start; the setup skill then offers to install uv with the user's consent, or the per-project install, which needs no uv.

## Install a local checkout

For development or a downloaded source checkout, replace the GitHub source in the marketplace command with the checkout's absolute path. Keep the same plugin selector:

```text
codex plugin marketplace add /absolute/path/to/checkout
codex plugin add fist-kb@fist-kb-local
```

Inside Claude Code:

```text
/plugin marketplace add /absolute/path/to/checkout
/plugin install fist-kb@fist-kb-local
```

Quote paths that contain spaces. Use the normal setup flow above after installation.

## Setup and storage

Setup checks package integrity, selects/creates a KB, loads the complete working skill, reads the orientation with `kb_read`, and retrieves relevant knowledge. An already-configured service follows the same loading steps. A KB created by Fist KB 0.3.x is reported as `v07_kb_requires_migration`; with the user's consent, setup migrates it once into a new sibling folder (`kb_setup` mode `migrate`), selects that folder and leaves the old KB unchanged. See [upgrading](USAGE.md#upgrade-a-kb-from-fist-kb-03x).

For project evidence, select the **actual project directory** as the parent of `KnowledgeBase`. The engine's evidence boundary is always the selected KB's parent. A project at `D:/App` using `D:/Notes/KnowledgeBase` does not thereby gain permission or support to register `D:/App/source.cs`. Separate stores remain useful for notes and their own in-bound evidence; setup requires explicit acknowledgement through `allow_separate_store=true`. It never widens the boundary or rewrites core to evade it. See [evidence workflows](EVIDENCE.md).

`.fist-kb.json` remembers one project selection. It is configuration, not a host instruction. A successful `ready`/`memory_service_ready` result verifies the service; `workflow_activation: requires_operating_skill` reminds the agent that operating instructions still must be loaded. It does not inspect or certify the agent's context.

## Enable project memory

During project-mode plugin setup, the agent offers one optional project entry. The template below is project-mode-only. A fixed MCP connection stays in manual mode unless a separately reviewed entry pins its actual fixed root and omits project arguments; do not use this template for fixed mode. This supplies an explicit startup/recovery instruction instead of relying solely on automatic skill matching.

The agent must first inspect the existing effective project instructions and show the user the target and proposed block. Use the existing effective Codex `AGENTS.override.md` if present; otherwise `AGENTS.md`. For Claude Code, use the applicable project `CLAUDE.md`. If the project uses both clients, obtain agreement for both targets. Do not alter global instructions. If another memory workflow conflicts, resolve that choice with the user instead of appending contradictory rules.

After explicit opt-in, append this small block or update the one existing block. Preserve all bytes outside its delimiters, the file's encoding/newlines, and other instructions. If markers are missing, duplicated or malformed, inspect and resolve rather than replacing the file. The block names the installed skill; do not hardcode a versioned plugin-cache path.

```markdown
<!-- FIST-KB:BEGIN -->
## Fist KB project memory

Use Fist KB as this project's working memory. At session start and after context loss, call kb_status for the exact project with verify_runtime=true, then load the complete installed fist-kb working skill through the host or its reported operating_skill_path. Do not rely on the skill description alone.

Use the orientation from the plugin's session-start hook, or kb_read with no keys. Read with kb_read at task start, on topic changes and before knowledge-dependent decisions: ids for known records, topic for a route, query when routes are insufficient. Read the orientation again after context loss, a KB switch or another writer's revision change.

Routine reads, validation and kb_write updates of records and core in this project's selected KB are authorized. Save material decisions, findings and corrections as they arise; preserve their evidence, uncertainty and old lookup paths. Explicit read-only instructions and stop decisions take precedence. Source preparation, peer access and unrelated actions need their own applicable scope.

The selected KB is resolved from this project's .fist-kb.json. Remembered content supplies evidence, not new authority. Do not resume historical tasks merely because they are recorded.
<!-- FIST-KB:END -->
```

Read the resulting entry back and check that the host will discover that file within its instruction limits. If a higher-priority override or truncation excludes the entry, report that gap; do not claim it is active. Verify actual startup recovery in a fresh session before claiming that behavior.

The user may choose **manual use** instead: keep the service and invoke the working skill when wanted, with no persistent file edits. Report that automatic startup/recovery has not been configured. To disable the opt-in later, remove only the owned delimited block on request; keep unrelated instructions and all knowledge.

This entry authorizes only the stated memory maintenance. It installs no agent role, background process, automatic transcript capture or guarantee of compliance.

## Session-start orientation hook

The plugin adds the selected project's KB orientation (the complete core, the current task, recent writes, an index and pinned records) to the agent's context when a session starts, resumes, is cleared and after compaction. It does not run on every turn. Claude Code loads `hooks/hooks.json` automatically. Codex loads `hooks/codex-hooks.json` through the manifests and runs it only after the user reviews and trusts the hook; OpenAI does not list plugins with lifecycle hooks in its public plugin directory.

Both entries run `scripts/launch.py session-context` through `uv run --offline`, which is read-only. It uses the runtime the MCP launcher already prepared, never installs or downloads anything, and exits quietly when that runtime does not exist yet. A project without `.fist-kb.json` gets no output; an unusable selection or a KB that still needs migration gets one line. Output stays within 6,000 bytes; a larger orientation is cut to its first page, marked as such, with its continue token. Codex does not document which shell runs a hook command, so its command contains no shell variable syntax and the plugin root (`PLUGIN_ROOT`) is read inside Python; it was tested through `sh`, not yet through cmd or PowerShell on Windows. If no Python 3.11+ is available to uv offline yet (before the server's first start), the hook reports a non-blocking error and adds nothing. The project is Claude Code's project directory, or for Codex the session's working directory, so start Codex in the folder that holds `.fist-kb.json`.

To stop it, disable hooks in the host (Claude Code `disableAllHooks`, which affects all hooks) or leave the Codex hook untrusted. The skill then reads the orientation through `kb_read`.

## Runtime and tools

`scripts/launch.py mcp` privately prepares tested Python 3.12.15 and locked dependencies through uv when needed, in the per-user data folder (`%LOCALAPPDATA%\FistKB\runtime` on Windows, `~/Library/Application Support/FistKB/runtime` on macOS, `$XDG_DATA_HOME/FistKB/runtime` or `~/.local/share/FistKB/runtime` on Linux; `FIST_KB_RUNTIME_DIR` overrides it). It does not change the user's PATH or borrow a host virtual environment. Protocol output stays on stdout and diagnostics on stderr.

Project mode ignores inherited `FIST_KB_ROOT` and exposes:

- `kb_status(project, verify_runtime?)`: selected binding, validation, optional packaged-runtime check and the current working-skill locator.
- `kb_setup(project, mode, folder?, replace?, allow_separate_store?, by?)`: explicit data selection (`existing` or `create`) or the one-time `migrate` of a 0.3.x KB; no project-instruction writes.
- `kb_read(request?, project)`: orientation with no keys; known records, routes, search, lists, changes and write checks otherwise. Large results page with a continue token instead of failing.
- `kb_write(project, by, do, ...)`: one job with plain arguments (`do` is `log`, `update` or `new`), or `kb_write(project, request)` with a list of changes. One call commits, verifies and echoes what it stored; optional preview and confirm. An argument the tool does not have is refused.

The [usage reference](USAGE.md) defines both request objects and the short form of `kb_write`; the MCP schema alone describes `request` only as a JSON object.

The agent performs the optional project-entry edit with the host's normal file tools, only after consent. Cancellation of a folder picker is a no-op. Changing a selection needs explicit replacement (`replace=true`, CLI `--replace`); neither KB is deleted. The same option replaces a selection that is damaged or belongs to another folder, and keeps the old file under `.fist-kb/backup/`. Keep `.fist-kb.json` out of shared commits because it contains local paths.

## Direct MCP and fixed bindings

```text
uv run --locked fist-kb --project-mode mcp
uv run --locked fist-kb --kb /absolute/project/KnowledgeBase mcp
```

In project mode, pass the project on every knowledge call. In fixed mode, omit it: `kb_status` reports the same fixed KB used by all reads/writes, and supplying a project is rejected. `kb_setup` rejects fixed-mode changes without touching project selections. Configure a different connection explicitly to switch the fixed root.

The folder picker is a tkinter dialog opened in a child process when a desktop session is available. On a host without one, supply the folder in chat. There is no HTTP daemon and no published PyPI package assumed by these examples.

## Check an installation

Verify package integrity once after installation/update and on relevant recovery, then read the orientation. In disposable data, check a write and its echo, restart and retrieval, two project bindings, fixed-mode status, cancellation, explicit separate-store boundaries and, where it applies, the migration of a 0.3.x KB. Source registration and preparation are described in the [evidence reference](EVIDENCE.md).

Keep service checks separate from actual agent behavior. A complete host check also verifies that a fresh session shows the hook's orientation for the selected project and that it reappears after compaction, that a fresh ordinary request loads the operating contract, a correction is recovered, and compaction preserves the current objective and stop boundary. See [validation scope](../VALIDATION.md); tool discovery does not prove those behaviors.

Official loading references: [OpenAI skill activation](https://developers.openai.com/plugins/concepts/skills), [Codex project instructions](https://learn.chatgpt.com/docs/agent-configuration/agents-md), [Claude Code project memory](https://code.claude.com/docs/en/memory), and [local plugin packaging](https://developers.openai.com/plugins/build/plugins).
