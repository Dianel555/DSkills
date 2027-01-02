---
name: codex-cc
description: |
  Delegates coding tasks from Codex to local Claude Code in print mode while preserving Claude's normal runtime customizations by default. Use when: (1) You want Codex to call Claude Code locally, (2) You need Claude-side skills, plugins, MCP servers, custom commands, CLAUDE.md rules, or workspace settings to stay active, (3) You want resumable Claude sessions from Codex via SESSION_ID, (4) You need thin `claude mcp` / `claude plugin` passthrough from the same bridge.
---

## Quick Start

```bash
python scripts/claude_bridge.py --cd "/path/to/project" --PROMPT "Analyze auth flow"
```

**Output:** JSON with `success`, `SESSION_ID`, `agent_messages`, `stream_file`
(the raw Claude JSONL stream), and optional `earlier_results`, `all_messages`, `stderr`, or `error`.

## Runtime Contract

- Verified against Claude Code 2.1.353.
- Default execution uses `claude -p` and does **not** force `--safe-mode`, `--bare`, `--disable-slash-commands`, or `--strict-mcp-config`.
- Claude Code therefore keeps its normal loading path for trusted-workspace customizations such as `CLAUDE.md`, skills, plugins, MCP servers, custom commands, and rules.
- `claude -p` skips the interactive trust dialog and silently ignores invalid settings files, so use this only in workspaces you already trust and whose `.claude` settings already validate.
- The bridge requests `stream-json`, persists each record immediately, and only treats Claude's final `result` record as a completed answer. Intermediate `assistant` records never mask a failed or incomplete turn.
- When background work starts later turns, Claude writes one `result` per turn. The last one decides `success` and `agent_messages`; non-empty answers of earlier turns are returned in `earlier_results` (oldest first, present only when non-empty), matching Claude's own `--output-format json`.
- The prompt follows a `--` end-of-options marker, so a prompt starting with `-` (for example a Markdown list) is not parsed as a Claude option.
- On Windows the PROMPT is delivered through stdin when `claude` resolves to a `.cmd`/`.bat` shim, so the prompt never passes through cmd.exe quoting and cannot hit the command-line length limit. It is written as UTF-8 bytes, so newlines are not converted to CRLF.

### Windows PATH Search

On Windows, the bridge prepends known Claude Code install directories to `PATH` before lookup:
1. `%USERPROFILE%\.local\bin` (native installer)
2. `%NPM_CONFIG_PREFIX%` or `%npm_config_prefix%` (npm custom prefix, if set)
3. `%APPDATA%\npm` (npm global)
4. `%LOCALAPPDATA%\npm` (alternative npm location)
5. `%ProgramFiles%\nodejs` (Node.js bin)

These are prepended only when they exist and aren't already on `PATH`. Python 3.12+ consults the Windows API `NeedCurrentDirectoryForExePathW` to decide whether to check the current directory; set `NoDefaultCurrentDirectoryInExePath` to disable this. See README.md for security implications.

## Parameters

```text
usage: claude_bridge.py [-h] --PROMPT PROMPT --cd CD [--SESSION_ID SESSION_ID]
                        [--model MODEL] [--effort {low,medium,high,xhigh,max}]
                        [--fallback-model FALLBACK_MODEL]
                        [--permission-mode {,acceptEdits,auto,bypassPermissions,manual,dontAsk,plan}]
                        [--permission-prompts {host,none}]
                        [--dangerously-skip-permissions] [--timeout TIMEOUT]
                        [--stream-file STREAM_FILE] [--return-all-messages]
                        {mcp,plugin} ...

options:
  --PROMPT PROMPT                Instruction for the task to send to Claude Code.
                                 For prompts starting with --, use --PROMPT= syntax
                                 (e.g., --PROMPT=--help) instead of --PROMPT with a space.
  --cd CD                        Workspace root for Claude Code (cwd + --add-dir).
  --SESSION_ID SESSION_ID        Resume a conversation by session UUID.
  --model MODEL                  Claude model override. Aliases resolve against the active endpoint.
  --effort LEVEL                 Reasoning effort level (Claude Code 2.1+).
  --fallback-model MODEL         Fallback when primary model unavailable (Claude Code 2.1+).
  --permission-mode ...          Claude permission mode override.
  --permission-prompts WHO       Who answers permission prompts: host (default) or none (Claude Code 2.1.259+).
  --dangerously-skip-permissions Bypass Claude permission checks.
  --timeout TIMEOUT              Bridge-level timeout in seconds. Omit for no bridge deadline.
  --stream-file STREAM_FILE      Raw Claude stream-json JSONL destination.
  --return-all-messages          Include parsed stream records in the result.

subcommands:
  mcp                            Thin passthrough to `claude mcp`.
  plugin                         Thin passthrough to `claude plugin`.
```

## Sessions

Capture `SESSION_ID` from the first successful response and reuse it for follow-ups.
`SESSION_ID` is empty when a run never established a session (claude produced no stream output):
resume only with an id the bridge actually returned.

```bash
# New Claude session
python scripts/claude_bridge.py --cd "/project" --PROMPT "Inspect failing tests"

# Resume the same Claude session
python scripts/claude_bridge.py --cd "/project" --SESSION_ID "uuid-from-response" --PROMPT "Now propose the fix"
```

## Passthrough

```bash
python scripts/claude_bridge.py mcp list
python scripts/claude_bridge.py plugin list
```
