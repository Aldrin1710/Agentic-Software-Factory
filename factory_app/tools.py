from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
READABLE_ROOTS = {"docs", "change_requests", "campusflow", "tests", "runs"}
BINARY_EXTENSIONS = {".db", ".png", ".jpg", ".jpeg", ".zip", ".pdf", ".docx"}
SECURITY_SCAN_ALLOWED_ROOTS = {
    "campusflow",
    "factory_app",
    "scripts",
    "tests",
    "docs",
    "change_requests",
}
DEFAULT_SEMGREP_TARGETS = ("campusflow", "factory_app", "scripts")
DEFAULT_GITLEAKS_TARGETS = ("campusflow", "factory_app", "scripts", "tests")
SEVERITY_LEVELS = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")
BLOCKING_SEVERITIES = {"CRITICAL", "HIGH"}
VALID_CHANGE_ID_RE = re.compile(r"^CR-[A-Z0-9]+(?:-[A-Z0-9]+)*$")
PROTECTED_EVIDENCE_FILES = {
    "factory-state.json",
    "00-change-request.md",
    "03-human-plan-decision.json",
    "human-plan-decision.json",
    "08-human-review-decisions.json",
    "human-review-decision.json",
    "12-release-decision.json",
    "human-release-decision.json",
    "human-requirements-decision.json",
}


def _safe_repo_path(relative_path: str) -> Path:
    candidate = (REPO_ROOT / relative_path).resolve()
    if REPO_ROOT not in candidate.parents and candidate != REPO_ROOT:
        raise ValueError("path escapes repository")
    return candidate


def _is_allowed_product_write(rel: Path) -> bool:
    """Allow writes strictly under campusflow/ or tests/product/."""
    if not rel.parts:
        return False
    if any(part.startswith(".") for part in rel.parts):
        return False
    if rel.suffix.lower() in BINARY_EXTENSIONS:
        return False
    if rel.parts[0] == "campusflow":
        return len(rel.parts) >= 2
    if rel.parts[0] == "tests":
        return len(rel.parts) >= 3 and rel.parts[1] == "product"
    return False


def list_repo_files(prefix: str = "") -> dict:
    """List files under an allowlisted read-only area."""
    prefix = prefix.strip().strip("/")
    if prefix:
        top = prefix.split("/", 1)[0]
        if top not in READABLE_ROOTS:
            return {"ok": False, "error": f"read not allowed under {top!r}"}
        root = _safe_repo_path(prefix)
    else:
        root = REPO_ROOT
    if not root.exists():
        return {"ok": False, "error": "path does not exist"}
    items = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(REPO_ROOT)
        if not prefix and rel.parts[0] not in READABLE_ROOTS:
            continue
        if any(part.startswith(".") for part in rel.parts):
            continue
        items.append(str(rel))
    return {"ok": True, "files": items[:250]}


def read_repo_file(relative_path: str) -> dict:
    """Read UTF-8 text from an allowlisted repository area."""
    path = _safe_repo_path(relative_path)
    rel = path.relative_to(REPO_ROOT)
    if not rel.parts or rel.parts[0] not in READABLE_ROOTS:
        return {"ok": False, "error": "read not allowed for this path"}
    if not path.is_file():
        return {"ok": False, "error": "file does not exist"}
    if path.suffix.lower() in {".db", ".png", ".jpg", ".jpeg", ".zip", ".pdf"}:
        return {"ok": False, "error": "binary file not supported"}
    text = path.read_text(encoding="utf-8")
    if len(text) > 40_000:
        text = text[:40_000] + "\n...[TRUNCATED]..."
    return {"ok": True, "path": str(rel), "content": text}


def run_baseline_verification() -> dict:
    """Run an allowlisted deterministic baseline. No arbitrary shell input."""
    commands = [
        [sys.executable, "-m", "pytest", "-q"],
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "campusflow",
            "tests",
            "factory_app",
            "scripts",
        ],
    ]
    results = []
    all_ok = True
    for command in commands:
        completed = subprocess.run(
            command, cwd=REPO_ROOT, text=True, capture_output=True, timeout=120, check=False
        )
        all_ok = all_ok and completed.returncode == 0
        results.append({
            "command": " ".join(command),
            "returncode": completed.returncode,
            "stdout": completed.stdout[-6000:],
            "stderr": completed.stderr[-3000:],
        })
    return {"ok": all_ok, "results": results}


def get_git_diff(
    paths: tuple[str, ...] = ("campusflow", "tests"),
    *,
    max_chars: int = 12_000,
) -> dict:
    """Return a bounded read-only git diff for allowlisted repo paths to save LLM tokens."""
    safe_paths = [p for p in paths if p in READABLE_ROOTS]
    cmd = ["git", "diff", "HEAD", "--", *safe_paths] if safe_paths else ["git", "diff", "HEAD"]
    completed = subprocess.run(
        cmd, cwd=REPO_ROOT, text=True, capture_output=True, timeout=30, check=False
    )
    if completed.returncode != 0:
        fallback = ["git", "diff", "--", *safe_paths] if safe_paths else ["git", "diff"]
        completed = subprocess.run(
            fallback, cwd=REPO_ROOT, text=True, capture_output=True, timeout=30, check=False
        )
    diff_text = completed.stdout or ""
    truncated = False
    if len(diff_text) > max_chars:
        diff_text = diff_text[:max_chars] + "\n...[TRUNCATED FOR TOKEN BUDGET]..."
        truncated = True
    return {
        "ok": completed.returncode == 0,
        "diff": diff_text,
        "truncated": truncated,
        "stderr": (completed.stderr or "")[-1000:],
    }


def write_run_evidence(change_id: str, filename: str, content: str) -> dict:
    """Write only non-protected evidence files strictly under runs/<CR-ID>/; never product code."""
    cleaned_id = str(change_id).strip()
    if not VALID_CHANGE_ID_RE.fullmatch(cleaned_id):
        return {
            "ok": False,
            "error": "invalid change_id; expected strict CR-<ID> without path separators",
        }
    cleaned_name = str(filename).strip()
    if (
        not cleaned_name
        or cleaned_name.startswith(".")
        or "/" in cleaned_name
        or "\\" in cleaned_name
        or ".." in cleaned_name
        or not cleaned_name.endswith((".md", ".json", ".txt"))
    ):
        return {"ok": False, "error": "invalid evidence filename"}
    if cleaned_name.lower() in PROTECTED_EVIDENCE_FILES:
        return {
            "ok": False,
            "error": f"cannot overwrite protected run file {cleaned_name!r}",
        }

    runs_root = (REPO_ROOT / "runs").resolve()
    folder = (runs_root / cleaned_id).resolve()
    if folder.parent != runs_root:
        return {"ok": False, "error": "change_id escapes runs directory"}
    path = (folder / cleaned_name).resolve()
    if path.parent != folder:
        return {"ok": False, "error": "filename escapes run directory"}

    folder.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return {"ok": True, "path": str(path.relative_to(REPO_ROOT))}


def write_product_file(relative_path: str, content: str) -> dict:
    """Bounded write tool for CoderAgent: strictly limited to campusflow/ and tests/product/."""
    try:
        path = _safe_repo_path(relative_path)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    rel = path.relative_to(REPO_ROOT)
    if not _is_allowed_product_write(rel):
        return {
            "ok": False,
            "error": (
                f"write not allowed for {str(rel)!r}; "
                "CoderAgent may only edit files under 'campusflow/' or 'tests/product/'"
            ),
        }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return {"ok": True, "path": str(rel), "bytes_written": len(content.encode("utf-8"))}


def edit_product_file(relative_path: str, old_text: str, new_text: str) -> dict:
    """Bounded edit tool for CoderAgent: replaces an exact unique snippet in product/test code."""
    if not old_text:
        return {"ok": False, "error": "old_text must be non-empty"}
    try:
        path = _safe_repo_path(relative_path)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    rel = path.relative_to(REPO_ROOT)
    if not _is_allowed_product_write(rel):
        return {
            "ok": False,
            "error": (
                f"edit not allowed for {str(rel)!r}; "
                "CoderAgent may only edit files under 'campusflow/' or 'tests/product/'"
            ),
        }
    if not path.is_file():
        return {"ok": False, "error": f"file does not exist: {str(rel)!r}"}
    original = path.read_text(encoding="utf-8")
    occurrences = original.count(old_text)
    if occurrences == 0:
        return {"ok": False, "error": "old_text not found in file"}
    if occurrences > 1:
        return {
            "ok": False,
            "error": f"old_text matched {occurrences} times; provide more surrounding context",
        }
    updated = original.replace(old_text, new_text, 1)
    path.write_text(updated, encoding="utf-8")
    return {"ok": True, "path": str(rel)}


def _empty_severity_counts() -> dict[str, int]:
    return {level: 0 for level in SEVERITY_LEVELS}


def _normalize_severity(raw: str | None, *, default: str = "INFO") -> str:
    if not raw:
        return default
    cleaned = str(raw).strip().upper()
    mapping = {
        "CRITICAL": "CRITICAL",
        "HIGH": "HIGH",
        "ERROR": "HIGH",
        "MEDIUM": "MEDIUM",
        "MODERATE": "MEDIUM",
        "WARNING": "MEDIUM",
        "WARN": "MEDIUM",
        "LOW": "LOW",
        "INFO": "INFO",
        "INFORMATIONAL": "INFO",
    }
    return mapping.get(cleaned, default)


def _resolve_executable(name: str) -> str | None:
    venv_candidate = Path(sys.executable).resolve().parent / name
    if venv_candidate.is_file():
        return str(venv_candidate)
    return shutil.which(name)


def _not_installed_scan_result(tool: str, category: str, message: str) -> dict[str, Any]:
    return {
        "tool": tool,
        "category": category,
        "ok": False,
        "available": False,
        "status": "NOT_INSTALLED",
        "blocks_flow": False,
        "command": tool,
        "returncode": None,
        "severity_counts": _empty_severity_counts(),
        "findings": [],
        "error": message,
        "stderr": "",
    }


def _validate_scan_targets(
    targets: list[str] | None,
    *,
    default_targets: tuple[str, ...],
) -> list[str]:
    requested = list(default_targets) if targets is None else list(targets)
    validated: list[str] = []
    for raw_target in requested:
        cleaned = str(raw_target).strip().strip("/")
        if not cleaned or cleaned.startswith("-") or cleaned.startswith("."):
            continue
        top = cleaned.split("/", 1)[0]
        if top not in SECURITY_SCAN_ALLOWED_ROOTS:
            continue
        try:
            resolved = _safe_repo_path(cleaned)
        except ValueError:
            continue
        if resolved.exists():
            validated.append(str(resolved.relative_to(REPO_ROOT)))
    return validated


def run_semgrep_scan(
    targets: list[str] | None = None,
    config: str = "p/python",
) -> dict[str, Any]:
    """Run deterministic SAST via Semgrep and return structured real findings."""
    selected_targets = _validate_scan_targets(targets, default_targets=DEFAULT_SEMGREP_TARGETS)
    cleaned_config = (config or "p/python").strip()
    if not cleaned_config or cleaned_config.startswith("-"):
        return {
            "tool": "semgrep",
            "category": "SAST",
            "ok": False,
            "available": True,
            "status": "ERROR",
            "blocks_flow": True,
            "command": "semgrep",
            "returncode": None,
            "severity_counts": _empty_severity_counts(),
            "findings": [],
            "error": f"Invalid semgrep config: {config!r}",
            "stderr": "",
        }

    executable = _resolve_executable("semgrep")
    if not executable:
        return _not_installed_scan_result(
            "semgrep",
            "SAST",
            "semgrep is not installed in this environment",
        )

    if not selected_targets:
        return {
            "tool": "semgrep",
            "category": "SAST",
            "ok": False,
            "available": True,
            "status": "ERROR",
            "blocks_flow": True,
            "command": executable,
            "returncode": None,
            "severity_counts": _empty_severity_counts(),
            "findings": [],
            "error": "No valid allowlisted scan targets exist in repository",
            "stderr": "",
        }

    command = [
        executable,
        "scan",
        "--config",
        cleaned_config,
        "--json",
        "--quiet",
        "--metrics=off",
        *selected_targets,
    ]
    command_str = " ".join(command)
    try:
        completed = subprocess.run(
            command,
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
            timeout=180,
            check=False,
        )
    except FileNotFoundError:
        return _not_installed_scan_result(
            "semgrep",
            "SAST",
            "semgrep binary could not be executed in this environment",
        )
    except subprocess.TimeoutExpired:
        return {
            "tool": "semgrep",
            "category": "SAST",
            "ok": False,
            "available": True,
            "status": "ERROR",
            "blocks_flow": True,
            "command": command_str,
            "returncode": None,
            "severity_counts": _empty_severity_counts(),
            "findings": [],
            "error": "semgrep scan timed out after 180s",
            "stderr": "",
        }

    stderr = (completed.stderr or "")[-3000:]
    raw_stdout = (completed.stdout or "").strip()
    try:
        payload = json.loads(raw_stdout) if raw_stdout else {}
    except json.JSONDecodeError as exc:
        return {
            "tool": "semgrep",
            "category": "SAST",
            "ok": False,
            "available": True,
            "status": "ERROR",
            "blocks_flow": True,
            "command": command_str,
            "returncode": completed.returncode,
            "severity_counts": _empty_severity_counts(),
            "findings": [],
            "error": f"Failed to parse semgrep JSON output: {exc}",
            "stderr": stderr or raw_stdout[-1000:],
        }

    counts = _empty_severity_counts()
    findings: list[dict[str, Any]] = []
    for item in payload.get("results", []):
        extra = item.get("extra") or {}
        metadata = extra.get("metadata") or {}
        raw_severity = extra.get("severity")
        if str(metadata.get("impact", "")).upper() == "CRITICAL":
            severity = "CRITICAL"
        else:
            severity = _normalize_severity(raw_severity, default="MEDIUM")
        counts[severity] += 1
        findings.append({
            "rule_id": str(item.get("check_id") or "unknown"),
            "severity": severity,
            "message": str(extra.get("message") or "").strip()[:400],
            "file": item.get("path"),
            "line": (item.get("start") or {}).get("line"),
        })

    semgrep_errors = payload.get("errors") or []
    has_blocking_findings = any(counts[level] > 0 for level in BLOCKING_SEVERITIES)
    fatal_error = (
        completed.returncode not in {0, 1}
        or (completed.returncode != 0 and not raw_stdout)
        or (bool(semgrep_errors) and completed.returncode != 0 and not findings)
    )

    if fatal_error:
        first_err = ""
        if semgrep_errors and isinstance(semgrep_errors[0], dict):
            first_err = str(semgrep_errors[0].get("message") or semgrep_errors[0])[:300]
        return {
            "tool": "semgrep",
            "category": "SAST",
            "ok": False,
            "available": True,
            "status": "ERROR",
            "blocks_flow": True,
            "command": command_str,
            "returncode": completed.returncode,
            "severity_counts": counts,
            "findings": findings,
            "error": first_err or f"semgrep exited with code {completed.returncode}",
            "stderr": stderr,
        }

    status = "FAIL" if has_blocking_findings else "PASS"
    return {
        "tool": "semgrep",
        "category": "SAST",
        "ok": not has_blocking_findings,
        "available": True,
        "status": status,
        "blocks_flow": has_blocking_findings,
        "command": command_str,
        "returncode": completed.returncode,
        "severity_counts": counts,
        "findings": findings,
        "error": None,
        "stderr": stderr,
    }


def _build_pip_audit_command() -> list[str] | None:
    venv_bin = Path(sys.executable).resolve().parent / "pip-audit"
    if venv_bin.is_file():
        return [
            str(venv_bin),
            "--format",
            "json",
            "--progress-spinner",
            "off",
            "--desc",
            "on",
            "--aliases",
            "on",
        ]
    if importlib.util.find_spec("pip_audit") is not None:
        return [
            sys.executable,
            "-m",
            "pip_audit",
            "--format",
            "json",
            "--progress-spinner",
            "off",
            "--desc",
            "on",
            "--aliases",
            "on",
        ]
    global_bin = shutil.which("pip-audit")
    if global_bin:
        cmd = [
            global_bin,
            "--format",
            "json",
            "--progress-spinner",
            "off",
            "--desc",
            "on",
            "--aliases",
            "on",
        ]
        purelib = sysconfig.get_paths().get("purelib")
        if purelib and Path(purelib).is_dir():
            cmd.extend(["--path", purelib])
        return cmd
    return None


def run_pip_audit_scan() -> dict[str, Any]:
    """Run deterministic SCA dependency auditing via pip-audit and return real structured output."""
    command = _build_pip_audit_command()
    if command is None:
        return _not_installed_scan_result(
            "pip-audit",
            "SCA",
            "pip-audit is not installed in this environment",
        )

    command_str = " ".join(command)
    try:
        completed = subprocess.run(
            command,
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
            timeout=180,
            check=False,
        )
    except FileNotFoundError:
        return _not_installed_scan_result(
            "pip-audit",
            "SCA",
            "pip-audit binary could not be executed in this environment",
        )
    except subprocess.TimeoutExpired:
        return {
            "tool": "pip-audit",
            "category": "SCA",
            "ok": False,
            "available": True,
            "status": "ERROR",
            "blocks_flow": True,
            "command": command_str,
            "returncode": None,
            "severity_counts": _empty_severity_counts(),
            "findings": [],
            "error": "pip-audit timed out after 180s",
            "stderr": "",
        }

    stderr = (completed.stderr or "")[-3000:]
    raw_stdout = (completed.stdout or "").strip()
    if not raw_stdout:
        if completed.returncode != 0:
            return {
                "tool": "pip-audit",
                "category": "SCA",
                "ok": False,
                "available": True,
                "status": "ERROR",
                "blocks_flow": True,
                "command": command_str,
                "returncode": completed.returncode,
                "severity_counts": _empty_severity_counts(),
                "findings": [],
                "error": (
                    f"pip-audit failed with exit code {completed.returncode} and no JSON output"
                ),
                "stderr": stderr,
            }
        payload: Any = {}
    else:
        try:
            payload = json.loads(raw_stdout)
        except json.JSONDecodeError as exc:
            return {
                "tool": "pip-audit",
                "category": "SCA",
                "ok": False,
                "available": True,
                "status": "ERROR",
                "blocks_flow": True,
                "command": command_str,
                "returncode": completed.returncode,
                "severity_counts": _empty_severity_counts(),
                "findings": [],
                "error": f"Failed to parse pip-audit JSON output: {exc}",
                "stderr": stderr or raw_stdout[-1000:],
            }

    if completed.returncode not in {0, 1} or not isinstance(payload, dict) or (
        completed.returncode == 1 and "dependencies" not in payload
    ):
        return {
            "tool": "pip-audit",
            "category": "SCA",
            "ok": False,
            "available": True,
            "status": "ERROR",
            "blocks_flow": True,
            "command": command_str,
            "returncode": completed.returncode,
            "severity_counts": _empty_severity_counts(),
            "findings": [],
            "error": f"pip-audit exited with code {completed.returncode}",
            "stderr": stderr,
        }

    counts = _empty_severity_counts()
    findings: list[dict[str, Any]] = []
    for dep in payload.get("dependencies", []):
        pkg_name = str(dep.get("name") or "unknown")
        pkg_version = str(dep.get("version") or "unknown")
        for vuln in dep.get("vulns") or []:
            severity = _normalize_severity(vuln.get("severity"), default="HIGH")
            counts[severity] += 1
            aliases = [str(a) for a in (vuln.get("aliases") or [])]
            fix_versions = [str(v) for v in (vuln.get("fix_versions") or [])]
            description = str(vuln.get("description") or "").strip()[:300]
            fix_note = f" (fix: {', '.join(fix_versions)})" if fix_versions else ""
            findings.append({
                "rule_id": str(vuln.get("id") or "unknown"),
                "severity": severity,
                "package": pkg_name,
                "version": pkg_version,
                "aliases": aliases,
                "fix_versions": fix_versions,
                "message": f"{pkg_name}=={pkg_version}: {description or vuln.get('id')}{fix_note}",
                "file": "pyproject.toml",
                "line": None,
            })

    has_blocking = any(counts[level] > 0 for level in BLOCKING_SEVERITIES)
    status = "FAIL" if has_blocking else "PASS"
    return {
        "tool": "pip-audit",
        "category": "SCA",
        "ok": not has_blocking,
        "available": True,
        "status": status,
        "blocks_flow": has_blocking,
        "command": command_str,
        "returncode": completed.returncode,
        "severity_counts": counts,
        "findings": findings,
        "error": None,
        "stderr": stderr,
    }


def _parse_gitleaks_findings(
    raw_stdout: str,
    *,
    source_prefix: str = "",
) -> list[dict[str, Any]]:
    cleaned = raw_stdout.strip()
    if not cleaned:
        return []
    parsed = json.loads(cleaned)
    if parsed is None:
        return []
    if not isinstance(parsed, list):
        raise ValueError("gitleaks JSON report must be a list")

    entries: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        raw_file = str(item.get("File") or "").strip()
        if source_prefix and raw_file and not raw_file.startswith(source_prefix):
            file_path = f"{source_prefix}/{raw_file}".replace("//", "/")
        else:
            file_path = raw_file or source_prefix or None
        rule_id = str(item.get("RuleID") or "secret-detected")
        description = str(item.get("Description") or "Potential hardcoded secret detected").strip()
        commit = str(item.get("Commit") or "").strip()
        line = item.get("StartLine")
        entries.append({
            "rule_id": rule_id,
            "severity": "CRITICAL",
            "message": f"{description} (secret redacted)",
            "file": file_path,
            "line": int(line) if isinstance(line, int) else None,
            "commit": commit[:12] if commit else None,
            "secret": "[REDACTED]",
        })
    return entries


def run_gitleaks_scan(targets: list[str] | None = None) -> dict[str, Any]:
    """Run deterministic secret scanning via gitleaks (git history + scoped working tree)."""
    executable = _resolve_executable("gitleaks")
    if not executable:
        return _not_installed_scan_result(
            "gitleaks",
            "SECRET_SCAN",
            "gitleaks is not installed in this environment",
        )

    selected_targets = _validate_scan_targets(targets, default_targets=DEFAULT_GITLEAKS_TARGETS)
    passes: list[tuple[list[str], str]] = []
    if (REPO_ROOT / ".git").exists():
        passes.append(
            (
                [
                    executable,
                    "detect",
                    "--source",
                    str(REPO_ROOT),
                    "--report-format",
                    "json",
                    "--report-path",
                    "-",
                    "--redact",
                    "--no-banner",
                    "--no-color",
                    "--exit-code",
                    "1",
                ],
                "",
            )
        )
    for target in selected_targets:
        passes.append(
            (
                [
                    executable,
                    "detect",
                    "--no-git",
                    "--source",
                    str(REPO_ROOT / target),
                    "--report-format",
                    "json",
                    "--report-path",
                    "-",
                    "--redact",
                    "--no-banner",
                    "--no-color",
                    "--exit-code",
                    "1",
                ],
                target,
            )
        )

    if not passes:
        return {
            "tool": "gitleaks",
            "category": "SECRET_SCAN",
            "ok": False,
            "available": True,
            "status": "ERROR",
            "blocks_flow": True,
            "command": executable,
            "returncode": None,
            "severity_counts": _empty_severity_counts(),
            "findings": [],
            "error": "No valid git repository or allowlisted targets to scan",
            "stderr": "",
        }

    commands_run: list[str] = []
    stderr_chunks: list[str] = []
    seen_keys: set[tuple[str, str | None, int | None]] = set()
    findings: list[dict[str, Any]] = []
    max_returncode = 0

    for command, prefix in passes:
        commands_run.append(" ".join(command))
        try:
            completed = subprocess.run(
                command,
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
                timeout=120,
                check=False,
            )
        except FileNotFoundError:
            return _not_installed_scan_result(
                "gitleaks",
                "SECRET_SCAN",
                "gitleaks binary could not be executed in this environment",
            )
        except subprocess.TimeoutExpired:
            return {
                "tool": "gitleaks",
                "category": "SECRET_SCAN",
                "ok": False,
                "available": True,
                "status": "ERROR",
                "blocks_flow": True,
                "command": " && ".join(commands_run),
                "returncode": None,
                "severity_counts": _empty_severity_counts(),
                "findings": findings,
                "error": "gitleaks scan timed out after 120s",
                "stderr": "\n".join(stderr_chunks)[-3000:],
            }

        if completed.stderr:
            stderr_chunks.append(completed.stderr.strip())
        max_returncode = max(max_returncode, completed.returncode)

        if completed.returncode not in {0, 1}:
            return {
                "tool": "gitleaks",
                "category": "SECRET_SCAN",
                "ok": False,
                "available": True,
                "status": "ERROR",
                "blocks_flow": True,
                "command": " && ".join(commands_run),
                "returncode": completed.returncode,
                "severity_counts": _empty_severity_counts(),
                "findings": findings,
                "error": f"gitleaks exited with code {completed.returncode}",
                "stderr": "\n".join(stderr_chunks)[-3000:],
            }

        try:
            parsed_entries = _parse_gitleaks_findings(completed.stdout or "", source_prefix=prefix)
        except (json.JSONDecodeError, ValueError) as exc:
            return {
                "tool": "gitleaks",
                "category": "SECRET_SCAN",
                "ok": False,
                "available": True,
                "status": "ERROR",
                "blocks_flow": True,
                "command": " && ".join(commands_run),
                "returncode": completed.returncode,
                "severity_counts": _empty_severity_counts(),
                "findings": findings,
                "error": f"Failed to parse gitleaks JSON output: {exc}",
                "stderr": "\n".join(stderr_chunks)[-3000:],
            }

        for entry in parsed_entries:
            dedup_key = (entry["rule_id"], entry["file"], entry["line"])
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                findings.append(entry)

    counts = _empty_severity_counts()
    counts["CRITICAL"] = len(findings)
    has_secrets = len(findings) > 0
    return {
        "tool": "gitleaks",
        "category": "SECRET_SCAN",
        "ok": not has_secrets,
        "available": True,
        "status": "FAIL" if has_secrets else "PASS",
        "blocks_flow": has_secrets,
        "command": " && ".join(commands_run),
        "returncode": 1 if has_secrets else max_returncode,
        "severity_counts": counts,
        "findings": findings,
        "error": None,
        "stderr": "\n".join(stderr_chunks)[-3000:],
    }


def run_security_scans() -> dict[str, Any]:
    """Run all deterministic security scanners (Semgrep, pip-audit, Gitleaks) and consolidate."""
    scanners = {
        "semgrep": run_semgrep_scan(),
        "pip-audit": run_pip_audit_scan(),
        "gitleaks": run_gitleaks_scan(),
    }

    total_counts = _empty_severity_counts()
    blocking_reasons: list[str] = []
    missing_scanners: list[str] = []

    for name, scan in scanners.items():
        for level in SEVERITY_LEVELS:
            total_counts[level] += int(scan.get("severity_counts", {}).get(level, 0))
        if scan.get("status") == "NOT_INSTALLED":
            missing_scanners.append(name)
        if scan.get("blocks_flow"):
            reason = scan.get("error") or (
                f"{name} reported {len(scan.get('findings', []))} blocking finding(s)"
            )
            blocking_reasons.append(f"{name}: {reason}")

    blocks_flow = bool(blocking_reasons)
    if blocks_flow:
        status = "BLOCKED"
        ok = False
    elif missing_scanners:
        status = "INCOMPLETE"
        ok = False
    else:
        status = "PASS"
        ok = True

    return {
        "ok": ok,
        "status": status,
        "blocks_flow": blocks_flow,
        "blocking_reasons": blocking_reasons,
        "missing_scanners": missing_scanners,
        "severity_counts": total_counts,
        "scanners": scanners,
    }
