"""
Codex Bridge Script for Claude Agent Skills.
Wraps the Codex CLI to provide a JSON-based interface for Claude.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Generator
from pathlib import Path


def _is_windows() -> bool:
    """Platform seam: patched in tests so no test mutates the shared os.name."""
    return os.name == "nt"


def _get_windows_npm_paths() -> list[Path]:
    """Return candidate directories for npm global installs on Windows."""
    if not _is_windows():
        return []
    paths: list[Path] = []
    env = os.environ
    if prefix := env.get("NPM_CONFIG_PREFIX") or env.get("npm_config_prefix"):
        paths.append(Path(prefix))
    if appdata := env.get("APPDATA"):
        paths.append(Path(appdata) / "npm")
    if localappdata := env.get("LOCALAPPDATA"):
        paths.append(Path(localappdata) / "npm")
    if programfiles := env.get("ProgramFiles"):
        paths.append(Path(programfiles) / "nodejs")
    return paths


def _augment_path_env(env: dict) -> None:
    """Prepend npm global directories to PATH if missing."""
    if not _is_windows():
        return
    path_key = next((k for k in env if k.upper() == "PATH"), "PATH")
    path_entries = [p for p in env.get(path_key, "").split(os.pathsep) if p]
    lower_set = {p.lower() for p in path_entries}
    for candidate in _get_windows_npm_paths():
        if candidate.is_dir() and str(candidate).lower() not in lower_set:
            path_entries.insert(0, str(candidate))
            lower_set.add(str(candidate).lower())
    env[path_key] = os.pathsep.join(path_entries)


def _resolve_executable(name: str, env: dict) -> str:
    """Resolve executable path, checking npm dirs for .cmd/.bat on Windows."""
    if os.path.isabs(name) or os.sep in name or (os.altsep and os.altsep in name):
        return name
    path_key = next((k for k in env if k.upper() == "PATH"), "PATH")
    path_val = env.get(path_key)
    win_exts = {".exe", ".cmd", ".bat", ".com"}
    if resolved := shutil.which(name, path=path_val):
        if _is_windows():
            suffix = Path(resolved).suffix.lower()
            if not suffix:
                resolved_dir = str(Path(resolved).parent)
                for ext in (".cmd", ".bat", ".exe", ".com"):
                    candidate = Path(resolved_dir) / f"{name}{ext}"
                    if candidate.is_file():
                        return str(candidate)
            elif suffix not in win_exts:
                return resolved
        return resolved
    if _is_windows():
        for base in _get_windows_npm_paths():
            for ext in (".cmd", ".bat", ".exe", ".com"):
                candidate = base / f"{name}{ext}"
                if candidate.is_file():
                    return str(candidate)
    return name


def _prepare_popen_cmd(cmd: list[str], env: dict):
    """Resolve executable and wrap Windows .cmd/.bat via cmd.exe."""
    popen_cmd = cmd.copy()
    exe_path = _resolve_executable(cmd[0], env)
    popen_cmd[0] = exe_path

    if _is_windows() and Path(exe_path).suffix.lower() in {".cmd", ".bat"}:
        # cmd.exe truncates argv at embedded \n/\r/\t; escape as literals here only.
        popen_cmd = [windows_escape(a) for a in popen_cmd]

        def _cmd_quote(arg: str) -> str:
            # Port of Rust std append_bat_arg (CVE-2024-24576 fix), adapted to the
            # npm .cmd shim re-parsing (%* then node/MSVC CRT rules). Always quote;
            # "" for an embedded quote, double backslash runs around quotes, and
            # %%cd:~,% for % so no %VAR% can form. ^ needs no escaping inside quotes.
            if not arg:
                return '""'
            out = ['"']
            backslashes = 0
            for ch in arg:
                if ch == "\\":
                    backslashes += 1
                    continue
                if ch == '"':
                    out.append("\\" * (backslashes * 2))
                    out.append('""')
                elif ch == "%":
                    out.append("\\" * backslashes)
                    out.append("%%cd:~,%")
                else:
                    out.append("\\" * backslashes)
                    out.append(ch)
                backslashes = 0
            out.append("\\" * (backslashes * 2))
            out.append('"')
            return "".join(out)

        cmdline = " ".join(_cmd_quote(a) for a in popen_cmd)
        comspec = env.get("COMSPEC", "cmd.exe")
        popen_cmd = f'"{comspec}" /d /s /c "{cmdline}"'
    return popen_cmd


def run_shell_command(
    cmd: list[str], idle_timeout: float = 600.0, stderr_sink: list[str] | None = None
) -> Generator[str, None, None]:
    """Execute a command and stream its output line-by-line.

    idle_timeout: terminate the process if no line is produced for this many
    seconds (0 disables). Launch errors, timeouts, and nonzero exits emit a
    synthetic `_bridge_fatal` event.
    stderr_sink: if provided, the child's stderr is drained into it on a separate
    thread (kept off stdout so it cannot corrupt the JSON stream).
    """
    env = os.environ.copy()
    _augment_path_env(env)
    # On the Windows .cmd/.bat path the whole prompt travels inside the cmd.exe
    # command line, which breaks at ~8k chars ("The command line is too long")
    # and re-parses quoting. codex exec accepts `-` as the PROMPT positional to
    # read the prompt from stdin, sidestepping both. Only the exec form ends
    # with `-- PROMPT`; passthrough (mcp/plugin) must keep stdin detached.
    stdin_prompt = None
    if _is_windows() and len(cmd) > 2 and cmd[0] == "codex" and cmd[1] == "exec" and cmd[-2] == "--":
        resolved = _resolve_executable(cmd[0], env)
        if Path(resolved).suffix.lower() in {".cmd", ".bat"}:
            stdin_prompt = cmd[-1]
            cmd = cmd[:-1] + ["-"]
    popen_cmd = _prepare_popen_cmd(cmd, env)

    try:
        process = subprocess.Popen(
            popen_cmd,
            shell=False,
            stdin=subprocess.PIPE if stdin_prompt is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    except OSError as error:
        message = (
            "codex binary not found in PATH"
            if isinstance(error, FileNotFoundError)
            else f"could not start codex: {error}"
        )
        yield json.dumps({"type": "error", "message": f"[bridge] {message}", "_bridge_fatal": True})
        return

    if stdin_prompt is not None and process.stdin is not None:

        def write_prompt() -> None:
            with contextlib.suppress(BrokenPipeError, OSError, ValueError):
                process.stdin.write(stdin_prompt)
            with contextlib.suppress(BrokenPipeError, OSError, ValueError):
                process.stdin.close()

        threading.Thread(target=write_prompt, daemon=True).start()

    def terminate_process_tree() -> None:
        # On the cmd.exe wrapper path, terminate() only kills the shell; the node
        # launcher and codex.exe survive as orphans and keep stdout open (the
        # reader thread then hangs). Kill the whole tree.
        if process.poll() is not None:
            return
        if _is_windows():
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
        if process.poll() is None:
            with contextlib.suppress(OSError):
                process.kill()

    output_queue: queue.Queue[str | None] = queue.Queue()

    def read_output() -> None:
        if process.stdout:
            for line in iter(process.stdout.readline, ""):
                # A completed turn can be followed by another turn or final output on disk.
                output_queue.put(line.rstrip("\r\n"))
            process.stdout.close()
        output_queue.put(None)

    def read_stderr() -> None:
        if process.stderr:
            for line in iter(process.stderr.readline, ""):
                if stderr_sink is not None:
                    stderr_sink.append(line.rstrip("\n"))
            process.stderr.close()

    # daemon: after a tree-kill that misses a grandchild, a blocked readline must
    # not keep the interpreter alive once the caller stops consuming the queue.
    thread = threading.Thread(target=read_output, daemon=True)
    thread.start()
    err_thread = threading.Thread(target=read_stderr, daemon=True)
    err_thread.start()

    last_activity = time.monotonic()
    fatal_error = ""
    while True:
        try:
            line = output_queue.get(timeout=0.5)
            last_activity = time.monotonic()
            if line is None:
                break
            yield line
        except queue.Empty:
            if process.poll() is not None and not thread.is_alive():
                break
            if idle_timeout and (time.monotonic() - last_activity) > idle_timeout:
                fatal_error = f"idle timeout after {idle_timeout:.0f}s with no output"
                terminate_process_tree()
                break

    try:
        returncode = process.wait(timeout=5)
        if returncode and not fatal_error:
            fatal_error = f"codex exited with status {returncode}"
    except subprocess.TimeoutExpired:
        fatal_error = fatal_error or "codex did not exit after closing stdout"
        terminate_process_tree()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)
    thread.join(timeout=5)
    err_thread.join(timeout=5)

    while not output_queue.empty():
        try:
            line = output_queue.get_nowait()
            if line is not None:
                yield line
        except queue.Empty:
            break

    if fatal_error:
        yield json.dumps({"type": "error", "message": f"[bridge] {fatal_error}", "_bridge_fatal": True})


def windows_escape(prompt):
    """Windows style string escaping for newlines and special chars in prompt text."""
    result = prompt.replace("\n", "\\n")
    result = result.replace("\r", "\\r")
    result = result.replace("\t", "\\t")
    return result


def configure_windows_stdio() -> None:
    """Configure stdout/stderr to use UTF-8 encoding on Windows."""
    if not _is_windows():
        return
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(ValueError, OSError):
                reconfigure(encoding="utf-8")


def emit(result: dict) -> None:
    print(json.dumps(result, indent=2, ensure_ascii=False))


_LOG_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\s+")


def collapse_stderr(lines: list[str]) -> str:
    """Each distinct stderr line once, first-seen order, with a repeat count.

    codex logs one `... without active item` ERROR per streamed delta
    (openai/codex#16801); the lines differ only in their tracing timestamp.
    """
    counts = Counter(_LOG_TIMESTAMP.sub("", line) for line in lines if line.strip())
    return "\n".join(f"{line}  [x{n}]" if n > 1 else line for line, n in counts.items())


def run_passthrough(subcommand: str, extra: list[str], timeout: float = 120.0) -> None:
    """Thin passthrough to `codex <subcommand> ...` (mcp / plugin management)."""
    env = os.environ.copy()
    _augment_path_env(env)
    cmd = ["codex", subcommand] + extra
    popen_cmd = _prepare_popen_cmd(cmd, env)
    try:
        cp = subprocess.run(
            popen_cmd,
            shell=False,
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        emit(
            {
                "success": cp.returncode == 0,
                "output": cp.stdout or "",
                "error": cp.stderr or "",
                "returncode": cp.returncode,
            }
        )
    except subprocess.TimeoutExpired:
        emit({"success": False, "output": "", "error": f"codex {subcommand} timed out", "returncode": -1})
    except FileNotFoundError:
        emit({"success": False, "output": "", "error": "codex binary not found in PATH", "returncode": 127})


def build_exec_cmd(args) -> tuple[list[str], str]:
    """Build `codex exec ...` argv from parsed run args."""
    last_fd, last_msg_path = tempfile.mkstemp(prefix="codex_last_", suffix=".txt")
    os.close(last_fd)

    cmd = [
        "codex",
        "exec",
        "--sandbox",
        args.sandbox,
        "--cd",
        args.cd,
        "--json",
        "--output-last-message",
        last_msg_path,
    ]

    if args.image:
        cmd.extend(["--image", ",".join(args.image)])

    if args.model:
        cmd.extend(["--model", args.model])

    if args.profile:
        cmd.extend(["--profile", args.profile])

    if args.yolo:
        cmd.append("--dangerously-bypass-approvals-and-sandbox")

    if args.skip_git_repo_check:
        cmd.append("--skip-git-repo-check")

    if args.ignore_user_config:
        cmd.append("--ignore-user-config")

    if args.dangerously_bypass_hook_trust:
        cmd.append("--dangerously-bypass-hook-trust")

    if args.SESSION_ID:
        cmd.extend(["resume", args.SESSION_ID])

    cmd += ["--", args.PROMPT]
    return cmd, last_msg_path


def cmd_run(args) -> None:
    cmd, last_msg_path = build_exec_cmd(args)

    all_messages = []
    agent_messages = ""
    success = True
    err_message = ""
    thread_id = None
    turn_completed = False
    bridge_failed = False
    stderr_sink: list[str] = []

    # Persist the raw JSONL stream incrementally so partial output survives a
    # crash/kill/timeout (the in-memory result is only printed once at the end).
    if args.stream_file:
        stream_path = args.stream_file
        stream_fp = open(stream_path, "w", encoding="utf-8")  # noqa: SIM115 (closed below)
    else:
        sfd, stream_path = tempfile.mkstemp(prefix="codex_stream_", suffix=".jsonl")
        stream_fp = os.fdopen(sfd, "w", encoding="utf-8")

    for line in run_shell_command(cmd, idle_timeout=args.idle_timeout, stderr_sink=stderr_sink):
        stream_fp.write(line + "\n")
        stream_fp.flush()
        try:
            line_dict = json.loads(line.strip())
            all_messages.append(line_dict)
            item = line_dict.get("item", {})
            item_type = item.get("type", "")
            if item_type == "agent_message":
                # codex emits one agent_message per preamble between tool calls
                # plus a final one; only the last non-empty text is the answer
                # (same semantics as --output-last-message). Concatenating them
                # pollutes the result with intermediate narration.
                agent_messages = item.get("text", "") or agent_messages
            if line_dict.get("thread_id") is not None:
                thread_id = line_dict.get("thread_id")
            if line_dict.get("_bridge_fatal"):
                bridge_failed = True
                success = False
            # Error/reconnect events appear either top-level (codex <= 0.130) or
            # item-level (codex 0.136: item.completed + item.type == "error").
            top_type = line_dict.get("type", "")
            if top_type == "turn.started":
                turn_completed = False
                agent_messages = ""
            elif top_type == "turn.completed":
                turn_completed = True
            elif top_type == "turn.failed":
                turn_completed = False
            err_text = ""
            if "fail" in top_type:
                err_text = (line_dict.get("error") or {}).get("message", "") or line_dict.get("message", "")
            elif "error" in top_type:
                err_text = line_dict.get("message", "")
            elif item_type == "error":
                err_text = item.get("message", "")
            if err_text:
                is_reconnecting = bool(re.match(r"^Reconnecting\.\.\.\s+\d+/\d+(\s|$)", err_text))
                if not is_reconnecting:
                    # Unconditional: the final reconciliation restores success
                    # only for turns that actually completed.
                    success = False
                    err_message += "\n\n[codex error] " + err_text

        except json.JSONDecodeError:
            err_message += "\n\n[json decode error] " + line
            continue

        except Exception as error:
            err_message += "\n\n[unexpected error] " + f"Unexpected error: {error}. Line: {line!r}"
            success = False
            continue

    stream_fp.close()

    # Prefer the final answer written by Codex. A corrupted final JSONL event
    # can leave an intermediate message as the last parseable agent_message.
    if turn_completed and not bridge_failed:
        try:
            file_msg = Path(last_msg_path).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            file_msg = ""
        if file_msg:
            agent_messages = file_msg

    if thread_id is None:
        success = False
        err_message = "Failed to get `SESSION_ID` from the codex session. \n\n" + err_message

    if len(agent_messages) == 0:
        success = False
        err_message = (
            "Failed to get `agent_messages` from the codex session. \n\n You can try to set `return_all_messages` to `True` to get the full reasoning information. "
            + err_message
        )

    if not turn_completed:
        # turn.failed / stream cut short: codex only emits the final answer
        # right before `turn.completed`, so every agent_message captured here
        # is an intermediate preamble. Hard failures (e.g. 429 retry
        # exhaustion) must surface instead of being masked by a preamble.
        success = False
        err_message = "The last Codex turn did not complete. Inspect `stream_file` for details." + (
            "\n\n" + err_message.lstrip() if err_message else ""
        )
    elif len(agent_messages) > 0 and thread_id is not None and not bridge_failed:
        # Turn completed with both thread_id and agent_messages → transient errors
        # mid-stream (reconnects, decode noise) must not bury the final answer.
        # Launch, process exit, and timeout failures still surface as errors.
        success = True
        err_message = ""

    if success:
        result = {
            "success": True,
            "SESSION_ID": thread_id,
            "agent_messages": agent_messages,
        }
    else:
        result = {"success": False, "error": err_message}

    result["stream_file"] = stream_path
    if stderr_sink:
        result["stderr"] = collapse_stderr(stderr_sink)

    if args.return_all_messages:
        result["all_messages"] = all_messages

    with contextlib.suppress(OSError):
        os.unlink(last_msg_path)

    emit(result)


def main():
    configure_windows_stdio()

    # Subcommand passthrough must bypass argparse so trailing args stay intact
    # (e.g. `mcp list`, `plugin marketplace list`).
    if len(sys.argv) > 1 and sys.argv[1] in ("mcp", "plugin"):
        run_passthrough(sys.argv[1], sys.argv[2:])
        return

    parser = argparse.ArgumentParser(description="Codex Bridge")
    parser.add_argument("--PROMPT", required=True, help="Instruction for the task to send to codex.")
    parser.add_argument("--cd", required=True, help="Set the workspace root for codex before executing the task.")
    parser.add_argument(
        "--sandbox",
        default="read-only",
        choices=["read-only", "workspace-write", "danger-full-access"],
        help="Sandbox policy for model-generated commands. Defaults to `read-only`.",
    )
    parser.add_argument(
        "--SESSION_ID",
        default="",
        help="Resume the specified session of the codex. Defaults to `None`, start a new session.",
    )
    parser.add_argument(
        "--skip-git-repo-check",
        action="store_true",
        default=True,
        help="Allow codex running outside a Git repository (useful for one-off directories).",
    )
    parser.add_argument(
        "--return-all-messages",
        action="store_true",
        help="Return all messages (e.g. reasoning, tool calls, etc.) from the codex session. Set to `False` by default, only the agent's final reply message is returned.",
    )
    parser.add_argument(
        "--image",
        action="append",
        default=[],
        help="Attach one or more image files to the initial prompt. Separate multiple paths with commas or repeat the flag.",
    )
    parser.add_argument(
        "--model",
        default="",
        help="The model to use for the codex session. This parameter is strictly prohibited unless explicitly specified by the user.",
    )
    parser.add_argument(
        "--yolo",
        action="store_true",
        help="Run every command without approvals or sandboxing. Only use when `sandbox` couldn't be applied.",
    )
    parser.add_argument(
        "--profile",
        default="",
        help="Configuration profile name to load from `~/.codex/config.toml`. This parameter is strictly prohibited unless explicitly specified by the user.",
    )
    parser.add_argument(
        "--stream-file",
        default="",
        help="Append each raw JSONL line here as it arrives so partial output survives a crash/kill/timeout. Empty -> auto temp file; the path is reported in the result.",
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=600.0,
        help="Terminate codex if no output is received for this many seconds (0 disables).",
    )
    parser.add_argument(
        "--ignore-user-config",
        action="store_true",
        help="Do not load `$CODEX_HOME/config.toml` (auth still uses CODEX_HOME). Isolates the session from user global config.",
    )
    parser.add_argument(
        "--dangerously-bypass-hook-trust",
        action="store_true",
        help="Run enabled Codex hooks without requiring persisted hook trust. DANGEROUS; only for vetted automation.",
    )

    # Document subcommands in --help without going through argparse positional parse.
    sub = parser.add_subparsers(dest="subcommand")
    sub.add_parser("mcp", help="Thin passthrough to `codex mcp` (list/get/add/remove/login/logout).")
    sub.add_parser("plugin", help="Thin passthrough to `codex plugin` (add/list/remove/marketplace).")

    args = parser.parse_args()
    cmd_run(args)


if __name__ == "__main__":
    main()
