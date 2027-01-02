# codex-cc

A Codex-facing DSkills bridge that shells out to local Claude Code and returns a stable JSON envelope.

## Overview

`codex-cc` is for the inverse direction of `cc-codex`: Codex calls Claude Code locally.

By default the bridge preserves Claude Code's normal runtime behavior. It does not force `--safe-mode`, `--bare`, `--disable-slash-commands`, or `--strict-mcp-config`, so trusted-workspace customizations such as `CLAUDE.md`, skills, plugins, MCP servers, custom commands, and rules continue to load the same way Claude normally would.

Two runtime caveats still come from Claude Code itself:

- `claude -p` skips the interactive trust dialog, so only use this in directories you already trust.
- Invalid settings files may be silently ignored in print mode, so if inheritance seems missing, validate the workspace `.claude` configuration first.

## Installation

Copy this skill to your Codex skills directory:

```bash
cp -r skills/codex-cc ~/.codex/skills/
```

The bridge expects a working local Claude Code installation available as `claude` on `PATH`. It is verified against Claude Code 2.1.353.

**On Windows**, the bridge prepends a few known install directories to `PATH` before looking up `claude`:
1. `%USERPROFILE%\.local\bin` (native installer, `.exe`)
2. `%NPM_CONFIG_PREFIX%` or `%npm_config_prefix%` (npm custom prefix, if set)
3. `%APPDATA%\npm` (npm global, usually `.cmd`)
4. `%LOCALAPPDATA%\npm` (alternative npm location)
5. `%ProgramFiles%\nodejs` (Node.js bin directory)

These directories are only prepended when they exist and aren't already on `PATH`. If npm and native installers are both present and both missing from `PATH`, the native one is picked first. If they're already on `PATH`, your `PATH` order decides which `claude` wins.

**Note**: On Python 3.11 and older Windows environments, `shutil.which` may check the current working directory before `PATH`. Python 3.12+ consults the Windows API `NeedCurrentDirectoryForExePathW` to decide whether to prepend the current directory; this behavior can be disabled by setting the environment variable `NoDefaultCurrentDirectoryInExePath`. A `claude.cmd` or `claude.exe` planted in the directory the bridge runs from could hijack the lookup on affected configurations. This is a pre-existing risk shared with `cc-codex`. Non-Windows platforms are unaffected.

## Usage

### Basic

```bash
python scripts/claude_bridge.py \
  --cd "/path/to/project" \
  --PROMPT "Analyze the auth flow" \
  --model sonnet \
  --effort high \
  --fallback-model haiku \
  --permission-prompts none
```

**New optional flags:**
- `--effort {low,medium,high,xhigh,max}`: Set reasoning effort level (Claude Code 2.1+)
- `--fallback-model <model>`: Fallback when the primary model is unavailable (Claude Code 2.1+)
- `--permission-prompts {host,none}`: Who answers permission prompts in print mode (Claude Code 2.1.259+). `none` denies automatically, useful for unattended runs.

### Resume a Claude session

```bash
# Initial turn
python scripts/claude_bridge.py --cd "/project" --PROMPT "Review the failing tests"

# Follow-up turn using the returned SESSION_ID
python scripts/claude_bridge.py --cd "/project" --SESSION_ID "uuid-from-response" --PROMPT "Now write the minimal fix"
```

### Permission overrides are explicit

```bash
python scripts/claude_bridge.py --cd "/project" --PROMPT "Run the test suite" --permission-mode plan
python scripts/claude_bridge.py --cd "/project" --PROMPT "Run unattended in sandbox" --dangerously-skip-permissions
```

### Claude management passthrough

```bash
python scripts/claude_bridge.py mcp list
python scripts/claude_bridge.py plugin list
python scripts/claude_bridge.py plugin marketplace list
```

## Parameters

| Parameter | Required | Description |
|-----------|----------|-------------|
| `--PROMPT` | Yes* | Task instruction for Claude Code. For prompts starting with `--`, use `--PROMPT=` syntax (e.g., `--PROMPT=--help`) instead of `--PROMPT ` with a space |
| `--cd` | Yes* | Workspace root used for both process `cwd` and `--add-dir` |
| `--SESSION_ID` | No | Resume an existing Claude conversation |
| `--model` | No | Claude model override. Aliases (e.g. `haiku`, `sonnet`) are resolved by Claude Code against the active endpoint, so a custom `ANTHROPIC_BASE_URL` may map them to a differently-named backend model |
| `--permission-mode` | No | Claude permission mode override |
| `--dangerously-skip-permissions` | No | Opt-in permission bypass |
| `--timeout` | No | Bridge-level timeout in seconds; omit it to wait without a bridge deadline |
| `--stream-file` | No | Raw Claude `stream-json` JSONL destination; omit it to create a temporary file |
| `--return-all-messages` | No | Include all parsed stream records in the returned envelope |

`*` Not required for `mcp` / `plugin` passthrough invocations.

## Output Format

Successful task execution:

```json
{
  "success": true,
  "SESSION_ID": "uuid",
  "agent_messages": "Claude response text",
  "stream_file": "/tmp/claude_stream_....jsonl",
  "earlier_results": ["optional answers of earlier turns"],
  "stderr": "optional diagnostic text"
}
```

The bridge reads Claude's streaming output incrementally and treats the final
`result` record as the authoritative completion message. Intermediate
`assistant` records remain available in `stream_file` and, when
`--return-all-messages` is set, in `all_messages`.

When background work (for example a background Bash task) starts another turn,
Claude Code writes one `result` record per turn. As with Claude Code's own
`--output-format json` (2.1.353+), the last turn decides `success` and
`agent_messages`, and the non-empty answers of earlier turns are returned in
`earlier_results`, oldest first. The field is present only when there was an
earlier answer; on a timeout or interrupt every answer received so far lands
there. A failed result that carries no text (the `error_*` subtypes, or an API
failure with an empty `result`) reports Claude's `errors`, or its `subtype`,
`terminal_reason` and `api_error_status`, instead of a generic message.

The prompt is passed after a `--` end-of-options marker, so prompts that start
with `-` (such as Markdown lists) are not parsed as Claude options.

When the bridge deadline fires, the error also reports the last transport-level
retry it observed (for example `claude timed out after 300.0s (last transport
error: HTTP 502 server_error, attempt 1/10)`), so an upstream or proxy outage is
distinguishable from a genuinely slow task.

Failed task execution:

```json
{
  "success": false,
  "SESSION_ID": "uuid-if-claude-was-launched",
  "error": "Failure reason",
  "stream_file": "/tmp/claude_stream_....jsonl",
  "stderr": "optional diagnostic text"
}
```

Passthrough output:

```json
{
  "success": true,
  "output": "...",
  "error": "",
  "returncode": 0
}
```
