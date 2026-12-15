"""Cross-platform shell resolution and process-tree management (Windows + POSIX).

Enables the FreeHand-derived stdlib runtime to execute natively on Windows
(using Git Bash / MSYS2 bash when available, avoiding the broken System32 WSL
bash stub, with PowerShell fallback) as well as Linux/macOS/Docker containers.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path
from typing import Any


_WINDOWS_BASH_CANDIDATES = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files\Git\usr\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
    r"C:\msys64\usr\bin\bash.exe",
)


def _is_windows_wsl_stub(path: str) -> bool:
    norm = os.path.normcase(os.path.abspath(path))
    return norm.endswith(os.path.normcase(r"\system32\bash.exe")) or norm.endswith(
        os.path.normcase(r"\sysnative\bash.exe")
    )


def resolve_shell(preferred: str | None = None) -> tuple[list[str], str]:
    """Return (argv_prefix, shell_kind) where shell_kind is 'bash' or 'powershell'.

    On POSIX: prefers bash, then sh -> ([shell, '-lc'], 'bash').
    On Windows: prefers Git Bash / MSYS2 bash (explicitly skipping C:\\Windows\\System32\\bash.exe
    which invokes WSL and breaks native Windows paths/network), falling back to powershell.exe.
    """
    if preferred:
        p = preferred.strip()
        low = p.lower()
        if low in ("powershell", "pwsh", "powershell.exe"):
            exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
            return [exe, "-NoProfile", "-NonInteractive", "-Command"], "powershell"
        if Path(p).is_file():
            return [p, "-c" if os.name == "nt" else "-lc"], "bash"

    if os.name != "nt":
        shell = shutil.which("bash") or shutil.which("sh") or "/bin/sh"
        return [shell, "-lc"], "bash"

    # Native Windows: prefer Git Bash over WSL System32 stub
    env_bash = os.environ.get("RILL_BASH_EXE") or os.environ.get("GIT_BASH_EXE")
    if env_bash and Path(env_bash).is_file():
        return [env_bash, "-c"], "bash"

    for cand in _WINDOWS_BASH_CANDIDATES:
        if Path(cand).is_file():
            return [cand, "-c"], "bash"

    found = shutil.which("bash")
    if found and not _is_windows_wsl_stub(found):
        return [found, "-c"], "bash"

    pwsh = shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
    return [pwsh, "-NoProfile", "-NonInteractive", "-Command"], "powershell"


def portable_tmpdir() -> str:
    """Return a forward-slash temporary directory path readable by both bash and native Python."""
    raw = tempfile.gettempdir()
    if os.name == "nt":
        return Path(raw).as_posix()
    return raw


def resolve_portable_path(raw: str) -> Path:
    """Resolve POSIX `/tmp/...` paths cleanly on native Windows alongside regular paths."""
    p = Path(raw)
    if p.exists():
        return p
    if os.name == "nt" and raw.startswith("/tmp/"):
        cand = Path(tempfile.gettempdir()) / raw[len("/tmp/"):]
        if cand.exists():
            return cand
    return p


def popen_shell(
    cmd: str,
    *,
    cwd: str | Path,
    stdout: Any,
    env: dict[str, str],
    preferred_shell: str | None = None,
) -> subprocess.Popen[Any]:
    """Spawn a shell command in its own process group (cross-platform)."""
    prefix, kind = resolve_shell(preferred_shell)
    run_env = dict(env)
    tmp_posix = portable_tmpdir()
    if os.name == "nt" and kind == "bash":
        # Prevent Git Bash / MSYS2 from mangling Windows paths/flags unnecessarily while keeping PATH intact.
        # Export a shared native-backed TMPDIR so bash redirects and native Windows Python agree on `$TMPDIR/...`.
        run_env.setdefault("MSYS2_ARG_CONV_EXCL", "*")
        run_env.setdefault("PYTHONIOENCODING", "utf-8")
        run_env["TMPDIR"] = tmp_posix
        run_env.setdefault("RILL_TMPDIR", tmp_posix)
        argv = [*prefix, cmd]
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdout=stdout,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
            env=run_env,
        )
    if os.name == "nt":
        run_env.setdefault("PYTHONIOENCODING", "utf-8")
        run_env.setdefault("TMPDIR", tmp_posix)
        run_env.setdefault("RILL_TMPDIR", tmp_posix)
        argv = [*prefix, cmd]
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdout=stdout,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
            env=run_env,
        )
    run_env.setdefault("TMPDIR", tmp_posix)
    run_env.setdefault("RILL_TMPDIR", tmp_posix)
    argv = [*prefix, cmd]
    return subprocess.Popen(
        argv,
        cwd=str(cwd),
        stdout=stdout,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        env=run_env,
    )


def kill_process_tree(proc: subprocess.Popen[Any] | None) -> None:
    """Terminate a spawned shell and all of its child processes cleanly on Windows and POSIX."""
    if proc is None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def run_with_tree_timeout(
    cmd: list[str],
    *,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float = 240.0,
) -> tuple[int, str, str, bool]:
    """Run an external command in its own process group and kill the entire tree on timeout.

    Uses temporary files rather than pipes so orphaned grandchildren cannot hold stdout/stderr open.
    Returns `(returncode, stdout_text, stderr_text, timed_out)`.
    """
    with tempfile.NamedTemporaryFile(mode="w+b", delete=False) as f_out, tempfile.NamedTemporaryFile(
        mode="w+b", delete=False
    ) as f_err:
        out_path = Path(f_out.name)
        err_path = Path(f_err.name)
    proc: subprocess.Popen[Any] | None = None
    timed_out = False
    try:
        popen_kwargs: dict[str, Any] = {
            "cwd": str(cwd) if cwd is not None else None,
            "env": env,
            "stdin": subprocess.DEVNULL,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True
        with open(out_path, "wb") as fo, open(err_path, "wb") as fe:
            proc = subprocess.Popen(cmd, stdout=fo, stderr=fe, **popen_kwargs)
            try:
                rc = proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                kill_process_tree(proc)
                try:
                    rc = proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    rc = -1
        stdout_text = out_path.read_text(encoding="utf-8", errors="replace")
        stderr_text = err_path.read_text(encoding="utf-8", errors="replace")
        return rc, stdout_text, stderr_text, timed_out
    finally:
        for p in (out_path, err_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
