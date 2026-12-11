"""Run ast-grep rules and convert matches to findings."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import cast

from scb_check.logging import get_logger
from scb_check.models import AstGrepHit
from scb_check.models import AstGrepSeverity

logger = get_logger(__name__)

# `ast-grep` before `sg`: on Linux, `sg` on `PATH` is often shadow-utils'
# group switcher rather than ast-grep.
_AST_GREP_BINARY_NAMES = ("ast-grep", "sg")


def run_sg(files: tuple[Path, ...], rules_path: Path) -> tuple[AstGrepHit, ...]:
    """Invoke ast-grep against ``files`` using ``rules_path``.

    The ast-grep installed with scb-check (next to the current Python
    interpreter, pinned by the ``ast-grep-cli`` dependency) is tried first,
    so results don't depend on whichever ast-grep version is on ``PATH``.
    ``ast-grep`` and then ``sg`` on ``PATH`` are retried if it is missing or
    fails; a fallback on ``PATH`` may be a different ast-grep version.
    Returns an empty tuple — never raises — when no binary succeeds,
    subprocess execution fails, all exits are non-zero, or the JSON payload
    is unparseable, so scb-check still produces clone and erosion numbers.
    Line and column numbers in the returned hits are 1-indexed.
    """
    commands = _commands(files, rules_path)
    last_failure: subprocess.CompletedProcess[str] | OSError | None = None
    for command in commands:
        result = _run_command(command)
        if isinstance(result, OSError):
            last_failure = result
            continue

        if result.returncode == 0:
            return _parse_hits(result.stdout)

        last_failure = result

    if last_failure is not None:
        _log_run_failure(last_failure)

    return ()


def _commands(files: tuple[Path, ...], rules_path: Path) -> tuple[tuple[str, ...], ...]:
    if not files or not rules_path.exists():
        logger.warning(
            "no files to scan or rules file missing",
            files=files,
            rules_path=rules_path,
            rules_exists=rules_path.exists(),
        )
        return ()

    ast_grep_binaries = _ast_grep_binaries()
    if not ast_grep_binaries:
        logger.warning("ast-grep binary not found", binary="ast-grep")
        return ()

    return tuple(
        (
            binary,
            "scan",
            "--json=stream",
            "-r",
            str(rules_path),
            *[str(path) for path in files],
        )
        for binary in ast_grep_binaries
    )


def _ast_grep_binaries() -> tuple[str, ...]:
    package_managed = (
        _python_env_executable(binary) for binary in _AST_GREP_BINARY_NAMES
    )
    on_path = (shutil.which(binary) for binary in _AST_GREP_BINARY_NAMES)
    candidates = (str(path) for path in (*package_managed, *on_path) if path)
    return tuple(dict.fromkeys(candidates))


def _python_env_executable(binary: str) -> Path | None:
    candidate = Path(sys.executable).parent / binary
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate

    return None


def _run_command(
    command: tuple[str, ...],
) -> subprocess.CompletedProcess[str] | OSError:
    try:
        return subprocess.run(  # noqa: S603
            command,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return exc


def _log_run_failure(failure: subprocess.CompletedProcess[str] | OSError) -> None:
    if isinstance(failure, OSError):
        logger.warning("failed to execute ast-grep", error=str(failure))
        return

    logger.warning(
        "ast-grep returned non-zero",
        returncode=failure.returncode,
        stderr=failure.stderr.strip(),
    )


def _parse_hits(stdout: str) -> tuple[AstGrepHit, ...]:
    hits = tuple(
        hit
        for line in stdout.splitlines()
        if line.strip()
        if (hit := _parse_hit(line)) is not None
    )
    return tuple(
        sorted(
            hits,
            key=lambda hit: (
                hit.file.as_posix(),
                hit.line,
                hit.col,
                hit.rule_id,
            ),
        ),
    )


def _parse_hit(line: str) -> AstGrepHit | None:
    try:
        payload = json.loads(line)
        start = payload["range"]["start"]
        end = payload["range"]["end"]
        return AstGrepHit(
            file=Path(payload["file"]).resolve(),
            line=int(start["line"]) + 1,
            end_line=int(end["line"]) + 1,
            col=int(start["column"]),
            end_col=int(end["column"]),
            rule_id=str(payload["ruleId"]),
            matched_text=str(payload["text"]),
            message=str(payload["message"]),
            severity=_severity(payload.get("severity")),
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("failed to parse ast-grep output", error=str(exc))
        return None


def _severity(value: object) -> AstGrepSeverity:
    return (
        cast("AstGrepSeverity", value)
        if value in {"info", "warning", "critical"}
        else "warning"
    )
