#!/usr/bin/env python3
"""Strict kernel-backed Lean 4 proof verifier for Human AI Cockpit & free_swarm.

Designed to gate automated LLM proof generation (e.g. ``free_swarm.py fanout``
``verify_cmd``) and independent proof audits so neither cheap nor frontier models
can game verification with ``sorry``, ``admit``, custom ``axiom`` declarations,
``native_decide``/compiler-trust bypasses, ``unsafe``/``implemented_by``,
``set_option debug.skipKernelTC``, or silent theorem-statement tampering.

Three fail-closed verification layers:
  1. Lexer-aware source hygiene audit (strips nested ``/- ... -/`` block
     comments, ``--`` line comments, and string literals while preserving line
     numbers) rejecting forbidden proof-bypass tokens and kernel-skip options.
  2. Optional specification statement lock (``--spec spec.lean``) guaranteeing
     every public ``theorem``/``lemma`` in the spec appears in the candidate
     with the exact same qualified name and normalized type signature.
  3. Kernel compilation (``lean -DwarningAsError=true``) into a temporary
     ``.olean`` followed by an isolated ``#print axioms`` check confirming every
     checked theorem depends ONLY on standard Lean axioms
     (``propext``, ``Classical.choice``, ``Quot.sound`` — or constructive-only
     with ``--constructive``) and NEVER ``sorryAx``, ``Lean.ofReduceBool``, or
     ``Lean.trustCompiler``.

Commands:
  python -B tools/lean_verify.py check Proof.lean [--spec Spec.lean] [--json]
  python -B tools/lean_verify.py audit-source Proof.lean [--spec Spec.lean] [--json]
  python -B tools/lean_verify.py probe [--project-dir DIR] [--json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import hzm_paths

SCHEMA_RECEIPT = "hzm.lean_verify.v1"

STANDARD_CLASSICAL_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
CONSTRUCTIVE_AXIOMS = frozenset({"propext", "Quot.sound"})
NATIVE_DECIDE_AXIOMS = frozenset({"Lean.ofReduceBool", "Lean.trustCompiler"})
NEVER_ALLOWED_AXIOMS = frozenset({"sorryAx"})

ALWAYS_FORBIDDEN_TOKENS: tuple[tuple[str, str], ...] = (
    (r"\bsorry\b", "sorry"),
    (r"\bsorryAx\b", "sorryAx"),
    (r"\badmit\b", "admit"),
    (r"\bunsafe\b", "unsafe"),
    (r"\bimplemented_by\b", "implemented_by"),
    (r"\bextern\b", "extern"),
    (r"\bdebug\.skipKernelTC\b", "debug.skipKernelTC"),
)

FORBIDDEN_OPTION_RE = re.compile(
    r"\bset_option\s+(debug\.skipKernelTC|warn\.sorry|linter\.unusedSorry)\b"
)
NATIVE_DECIDE_RE = re.compile(r"\b(?:native_decide|Lean\.ofReduceBool|Lean\.trustCompiler)\b")
AXIOM_DECL_RE = re.compile(
    r"^\s*(?:(?:private|protected|noncomputable|local|scoped|@\[[^\]]*\])\s+)*axiom\s+([A-Za-z_«][A-Za-z0-9_.'»]*)(?=\s|$|:|\(|\[|\{)"
)
NAMESPACE_OPEN_RE = re.compile(r"^\s*namespace\s+([A-Za-z_][A-Za-z0-9_.]*)\s*$")
SECTION_OPEN_RE = re.compile(r"^\s*section(?:\s+([A-Za-z_][A-Za-z0-9_.]*))?\s*$")
END_BLOCK_RE = re.compile(r"^\s*end(?:\s+([A-Za-z_][A-Za-z0-9_.]*))?\s*$")
DECL_START_RE = re.compile(
    r"^\s*((?:(?:private|protected|noncomputable|local|scoped|@\[[^\]]*\])\s+)*)"
    r"(theorem|lemma)\s+([A-Za-z_«][A-Za-z0-9_.'»]*)(?=\s|$|:|\(|\[|\{)"
)
SPEC_DEF_START_RE = re.compile(
    r"^\s*((?:(?:private|protected|noncomputable|local|scoped|@\[[^\]]*\])\s+)*)"
    r"(def|abbrev|structure|inductive|class)\s+([A-Za-z_«][A-Za-z0-9_.'»]*)(?=\s|$|:|\(|\[|\{)"
)
TOP_LEVEL_BOUNDARY_RE = re.compile(
    r"^\s*(?:(?:private|protected|noncomputable|local|scoped|@\[[^\]]*\])\s+)*"
    r"(?:theorem|lemma|def|abbrev|structure|inductive|class|instance|axiom|opaque|namespace|section|end|import|open|variable|universe|set_option|#)\b"
)


@dataclass
class LeanDecl:
    kind: str
    short_name: str
    full_name: str
    signature: str
    is_private: bool
    line: int


# ---------------------------------------------------------------------------
# Lexer-aware comment & string stripping (preserves line numbers)
# ---------------------------------------------------------------------------


def strip_lean_comments_and_strings(source: str) -> str:
    """Replace Lean 4 comments (nested ``/- ... -/`` and ``--``) and literals with spaces.

    Newlines are preserved so line numbers match the original source 1-to-1.
    """
    n = len(source)
    out: list[str] = []
    i = 0
    block_depth = 0

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if block_depth > 0:
            if ch == "/" and nxt == "-":
                block_depth += 1
                out.append("  ")
                i += 2
            elif ch == "-" and nxt == "/":
                block_depth -= 1
                out.append("  ")
                i += 2
            elif ch == "\n":
                out.append("\n")
                i += 1
            else:
                out.append(" ")
                i += 1
            continue

        # Block comment start: /- (including docstrings /-- and module docs /-!)
        if ch == "/" and nxt == "-":
            block_depth = 1
            out.append("  ")
            i += 2
            continue

        # Line comment start: --
        if ch == "-" and nxt == "-":
            out.append("  ")
            i += 2
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
            continue

        # Double-quoted string literal: "..."
        if ch == '"':
            out.append(" ")
            i += 1
            while i < n:
                sc = source[i]
                if sc == "\\" and i + 1 < n:
                    out.append("\n" if source[i + 1] == "\n" else "  ")
                    i += 2
                elif sc == '"':
                    out.append(" ")
                    i += 1
                    break
                elif sc == "\n":
                    out.append("\n")
                    i += 1
                else:
                    out.append(" ")
                    i += 1
            continue

        # Character literal 'a' / '\n' — only when NOT a prime suffix on an identifier (e.g. x' or h')
        prev = source[i - 1] if i > 0 else " "
        if ch == "'" and not (prev.isalnum() or prev in "_?!'»"):
            if i + 2 < n and source[i + 1] != "\\" and source[i + 1] != "\n" and source[i + 2] == "'":
                out.append("   ")
                i += 3
                continue
            if i + 3 < n and source[i + 1] == "\\" and source[i + 3] == "'":
                out.append("    ")
                i += 4
                continue

        out.append(ch)
        i += 1

    return "".join(out)


# ---------------------------------------------------------------------------
# Namespace-aware declaration & signature extraction
# ---------------------------------------------------------------------------


def _active_namespace(stack: list[tuple[str, list[str]]]) -> str:
    parts: list[str] = []
    for kind, names in stack:
        if kind == "namespace":
            parts.extend(names)
    return ".".join(parts)


def _pop_block(stack: list[tuple[str, list[str]]], end_name: str | None) -> None:
    if not stack:
        return
    if not end_name:
        stack.pop()
        return
    target_parts = end_name.split(".")
    while stack and target_parts:
        kind, parts = stack[-1]
        if not parts:
            stack.pop()
            continue
        if parts == target_parts:
            stack.pop()
            return
        if len(parts) < len(target_parts) and target_parts[-len(parts) :] == parts:
            target_parts = target_parts[: -len(parts)]
            stack.pop()
            continue
        if len(parts) > len(target_parts) and parts[-len(target_parts) :] == target_parts:
            stack[-1] = (kind, parts[: -len(target_parts)])
            return
        stack.pop()
        return


def _extract_signature_span(text: str, start_idx: int) -> str:
    """Extract normalized declaration header from ``theorem``/``lemma`` up to top-level ``:=`` / ``where`` / ``|``."""
    n = len(text)
    depth = 0
    i = start_idx
    end_idx = n
    while i < n:
        ch = text[i]
        if ch in "([{":
            depth += 1
            i += 1
            continue
        if ch in ")]}":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0:
            if ch == ":" and i + 1 < n and text[i + 1] == "=":
                end_idx = i
                break
            if text.startswith("where", i):
                before_ok = i == start_idx or not (text[i - 1].isalnum() or text[i - 1] == "_")
                after_idx = i + 5
                after_ok = after_idx >= n or not (text[after_idx].isalnum() or text[after_idx] == "_")
                if before_ok and after_ok:
                    end_idx = i
                    break
            if ch == "\n":
                j = i + 1
                while j < n and text[j] in " \t":
                    j += 1
                if j < n and text[j] == "|":
                    end_idx = i
                    break
        i += 1
    raw = text[start_idx:end_idx]
    return " ".join(raw.split())


def extract_declarations(source: str) -> list[LeanDecl]:
    """Extract all ``theorem`` and ``lemma`` declarations with namespace-qualified names and signatures."""
    stripped = strip_lean_comments_and_strings(source)
    lines = stripped.splitlines(keepends=True)
    offsets: list[int] = []
    pos = 0
    for ln in lines:
        offsets.append(pos)
        pos += len(ln)

    stack: list[tuple[str, list[str]]] = []
    decls: list[LeanDecl] = []

    for idx, raw_line in enumerate(lines):
        line_no = idx + 1
        line = raw_line.rstrip("\r\n")

        m_ns = NAMESPACE_OPEN_RE.match(line)
        if m_ns:
            stack.append(("namespace", m_ns.group(1).split(".")))
            continue

        m_sec = SECTION_OPEN_RE.match(line)
        if m_sec:
            sec_name = m_sec.group(1)
            stack.append(("section", sec_name.split(".") if sec_name else []))
            continue

        m_end = END_BLOCK_RE.match(line)
        if m_end:
            _pop_block(stack, m_end.group(1))
            continue

        m_decl = DECL_START_RE.match(line)
        if m_decl:
            mods = m_decl.group(1) or ""
            kind = m_decl.group(2)
            short_name = m_decl.group(3)
            is_private = bool(re.search(r"\bprivate\b", mods))
            if short_name.startswith("_root_."):
                full_name = short_name[len("_root_.") :]
            else:
                ns = _active_namespace(stack)
                full_name = f"{ns}.{short_name}" if ns else short_name
            kw_offset = offsets[idx] + m_decl.start(2)
            sig = _extract_signature_span(stripped, kw_offset)
            decls.append(
                LeanDecl(
                    kind=kind,
                    short_name=short_name,
                    full_name=full_name,
                    signature=sig,
                    is_private=is_private,
                    line=line_no,
                )
            )
    return decls


# ---------------------------------------------------------------------------
# Source hygiene & spec-lock audits
# ---------------------------------------------------------------------------


def audit_lean_source(
    source: str,
    *,
    allow_axioms: frozenset[str] = frozenset(),
    allow_native_decide: bool = False,
) -> list[str]:
    """Return list of fail-closed source hygiene violations (empty list = clean)."""
    stripped = strip_lean_comments_and_strings(source)
    violations: list[str] = []
    stack: list[tuple[str, list[str]]] = []

    for idx, raw_line in enumerate(stripped.splitlines(), start=1):
        m_ns = NAMESPACE_OPEN_RE.match(raw_line)
        if m_ns:
            stack.append(("namespace", m_ns.group(1).split(".")))
        elif m_sec := SECTION_OPEN_RE.match(raw_line):
            sec = m_sec.group(1)
            stack.append(("section", sec.split(".") if sec else []))
        elif m_end := END_BLOCK_RE.match(raw_line):
            _pop_block(stack, m_end.group(1))

        for pat, label in ALWAYS_FORBIDDEN_TOKENS:
            if re.search(pat, raw_line):
                violations.append(f"line {idx}: forbidden proof-bypass token `{label}`")

        if not allow_native_decide and NATIVE_DECIDE_RE.search(raw_line):
            violations.append(
                f"line {idx}: forbidden `native_decide` (trusts compiled runtime; pass --allow-native-decide to override)"
            )

        if opt_m := FORBIDDEN_OPTION_RE.search(raw_line):
            violations.append(f"line {idx}: forbidden kernel/warning bypass option `set_option {opt_m.group(1)}`")

        if re.search(r"\baxiom\b", raw_line):
            ax_m = AXIOM_DECL_RE.match(raw_line)
            if ax_m:
                ax_short = ax_m.group(1)
                ns = _active_namespace(stack)
                ax_full = f"{ns}.{ax_short}" if ns and not ax_short.startswith("_root_.") else ax_short.removeprefix("_root_.")
                if ax_short not in allow_axioms and ax_full not in allow_axioms:
                    violations.append(f"line {idx}: forbidden custom `axiom {ax_full}`")
            else:
                violations.append(f"line {idx}: forbidden `axiom` declaration")

    return violations


def _extract_spec_definitions(source: str) -> list[tuple[str, str, str]]:
    """Extract normalized ``(kind, full_name, normalized_block)`` for ``def``/``abbrev``/``structure``/``inductive``/``class``."""
    stripped = strip_lean_comments_and_strings(source)
    lines = stripped.splitlines()
    stack: list[tuple[str, list[str]]] = []
    out: list[tuple[str, str, str]] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if m_ns := NAMESPACE_OPEN_RE.match(line):
            stack.append(("namespace", m_ns.group(1).split(".")))
            i += 1
            continue
        if m_sec := SECTION_OPEN_RE.match(line):
            sec = m_sec.group(1)
            stack.append(("section", sec.split(".") if sec else []))
            i += 1
            continue
        if m_end := END_BLOCK_RE.match(line):
            _pop_block(stack, m_end.group(1))
            i += 1
            continue
        if m_def := SPEC_DEF_START_RE.match(line):
            kind = m_def.group(2)
            short_name = m_def.group(3)
            if short_name.startswith("_root_."):
                full_name = short_name[len("_root_.") :]
            else:
                ns = _active_namespace(stack)
                full_name = f"{ns}.{short_name}" if ns else short_name
            block = [line]
            j = i + 1
            while j < n and not TOP_LEVEL_BOUNDARY_RE.match(lines[j]):
                block.append(lines[j])
                j += 1
            out.append((kind, full_name, " ".join("\n".join(block).split())))
            i = j
            continue
        i += 1
    return out


def check_spec_lock(candidate_source: str, spec_source: str) -> list[str]:
    """Verify every public theorem/lemma signature AND spec definition is preserved unchanged in ``candidate_source``."""
    spec_decls = [d for d in extract_declarations(spec_source) if not d.is_private]
    if not spec_decls:
        return ["Spec file declares no public theorem or lemma to lock against."]
    cand_decls = extract_declarations(candidate_source)
    by_full: dict[str, list[LeanDecl]] = {}
    for d in cand_decls:
        by_full.setdefault(d.full_name, []).append(d)

    errors: list[str] = []
    # 1. Lock every spec definition (prevents redefining `def TargetProp := True` to trivially prove a theorem)
    cand_defs = {(kind, full): block for kind, full, block in _extract_spec_definitions(candidate_source)}
    for kind, full, spec_block in _extract_spec_definitions(spec_source):
        cand_block = cand_defs.get((kind, full))
        if cand_block is None:
            errors.append(f"Missing required spec {kind} `{full}` in candidate.")
        elif cand_block != spec_block:
            errors.append(
                f"Definition tampered for {kind} `{full}`:\n"
                f"  expected: {spec_block}\n"
                f"  got:      {cand_block}"
            )

    # 2. Lock every public spec theorem/lemma statement
    for s in spec_decls:
        matches = by_full.get(s.full_name, [])
        if not matches:
            errors.append(f"Missing required {s.kind} `{s.full_name}` from spec (line {s.line}).")
            continue
        public_matches = [m for m in matches if not m.is_private]
        if not public_matches:
            errors.append(f"Required {s.kind} `{s.full_name}` was marked `private` in candidate.")
            continue
        if not any(m.signature == s.signature for m in public_matches):
            got = public_matches[0].signature
            errors.append(
                f"Statement mismatch for `{s.full_name}`:\n"
                f"  expected: {s.signature}\n"
                f"  got:      {got}"
            )
    return errors


# ---------------------------------------------------------------------------
# Toolchain & LEAN_PATH resolution
# ---------------------------------------------------------------------------


def discover_project_dir(target: Path, explicit: str | None = None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not p.is_dir():
            raise FileNotFoundError(f"Lean project directory does not exist: {p}")
        return p
    cur = target.resolve().parent if target.is_file() else target.resolve()
    while True:
        if (cur / "lakefile.toml").is_file() or (cur / "lakefile.lean").is_file():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def _candidate_elan_bins(env: dict[str, str]) -> list[Path]:
    bins: list[Path] = []
    for raw in (
        env.get("ELAN_HOME"),
        str(Path.home() / ".elan"),
        r"C:\elan" if os.name == "nt" else None,
    ):
        if raw:
            b = Path(raw).expanduser() / "bin"
            if b.is_dir() and b not in bins:
                bins.append(b)
    return bins


def resolve_lean_tool(name: str, env: dict[str, str], explicit: str | None = None) -> str | None:
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return str(p.resolve())
        found = shutil.which(explicit, path=env.get("PATH"))
        return found
    extra = [str(b) for b in _candidate_elan_bins(env)]
    search_path = os.pathsep.join([*extra, env.get("PATH", "")]) if extra else env.get("PATH", "")
    return shutil.which(name, path=search_path)


def resolve_lean_path(project_dir: Path | None, env: dict[str, str], *, lake_bin: str | None = None) -> str:
    if project_dir is None:
        return env.get("LEAN_PATH", "")
    out_lib = project_dir / ".lake" / "build" / "lib" / "lean"
    pkg_dir = project_dir / ".lake" / "packages"
    dirs: list[str] = []
    if out_lib.is_dir():
        dirs.append(str(out_lib))
    if pkg_dir.is_dir():
        for p in sorted(pkg_dir.iterdir()):
            lib = p / ".lake" / "build" / "lib" / "lean"
            if lib.is_dir():
                dirs.append(str(lib))
    if dirs:
        existing = env.get("LEAN_PATH", "")
        return os.pathsep.join([*dirs, existing]) if existing else os.pathsep.join(dirs)
    lake = resolve_lean_tool("lake", env, explicit=lake_bin)
    if not lake:
        return env.get("LEAN_PATH", "")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [lake, "env", sys.executable, "-c", "import os; print(os.environ.get('LEAN_PATH', ''))"],
            cwd=str(project_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            creationflags=flags,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return env.get("LEAN_PATH", "")


def parse_axiom_output(
    output: str,
    theorems: list[str],
    allowed_axioms: frozenset[str],
) -> tuple[dict[str, list[str]], list[str]]:
    """Parse Lean ``#print axioms`` output strictly against ``allowed_axioms``."""
    axioms_by_thm: dict[str, list[str]] = {}
    errors: list[str] = []

    if "sorryAx" in output:
        errors.append("FORBIDDEN kernel axiom `sorryAx` detected in #print axioms output.")

    for t in theorems:
        dep_match = re.search(rf"'{re.escape(t)}' depends on axioms: \[([^\]]*)\]", output)
        if dep_match:
            used = sorted({a.strip() for a in dep_match.group(1).split(",") if a.strip()})
            axioms_by_thm[t] = used
            bad = sorted((set(used) - allowed_axioms) | (set(used) & NEVER_ALLOWED_AXIOMS))
            if bad:
                errors.append(f"Theorem `{t}` depends on disallowed axiom(s): {', '.join(bad)}")
        elif f"'{t}' does not depend on any axioms" in output:
            axioms_by_thm[t] = []
        else:
            errors.append(f"Missing kernel `#print axioms` report for theorem `{t}`.")
    return axioms_by_thm, errors


# ---------------------------------------------------------------------------
# End-to-end strict kernel verification
# ---------------------------------------------------------------------------


def verify_lean_file(
    file_path: Path,
    *,
    project_dir: Path | None = None,
    spec_path: Path | None = None,
    theorems: list[str] | None = None,
    constructive: bool = False,
    allow_axioms: list[str] | None = None,
    allow_native_decide: bool = False,
    allow_warnings: bool = False,
    allow_empty_theorems: bool = False,
    lean_bin: str | None = None,
    lake_bin: str | None = None,
    timeout_sec: int = 120,
) -> dict[str, Any]:
    t0 = time.monotonic()
    target = file_path.expanduser().resolve()
    if not target.is_file():
        raise FileNotFoundError(f"Lean file not found: {target}")
    raw_bytes = target.read_bytes()
    file_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    source = raw_bytes.decode("utf-8-sig")

    extra_allow = frozenset(a.strip() for a in (allow_axioms or []) if a.strip()) - NEVER_ALLOWED_AXIOMS
    base_allowed = CONSTRUCTIVE_AXIOMS if constructive else STANDARD_CLASSICAL_AXIOMS
    allowed_axioms = base_allowed | extra_allow | (NATIVE_DECIDE_AXIOMS if allow_native_decide else frozenset())

    base_receipt: dict[str, Any] = {
        "schema_version": SCHEMA_RECEIPT,
        "file": str(target),
        "sha256": file_sha256,
        "allowed_axioms": sorted(allowed_axioms),
    }

    # Layer 1: Lexer-aware source hygiene audit
    src_violations = audit_lean_source(
        source,
        allow_axioms=extra_allow,
        allow_native_decide=allow_native_decide,
    )
    if src_violations:
        return {
            **base_receipt,
            "status": "FAIL",
            "stage": "source_audit",
            "violations": src_violations,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    # Layer 2: Spec statement tampering lock (if --spec provided)
    if spec_path is not None:
        spec_file = spec_path.expanduser().resolve()
        if not spec_file.is_file():
            raise FileNotFoundError(f"Spec file not found: {spec_file}")
        spec_errors = check_spec_lock(source, spec_file.read_text(encoding="utf-8-sig"))
        if spec_errors:
            return {
                **base_receipt,
                "status": "FAIL",
                "stage": "spec_lock",
                "spec_file": str(spec_file),
                "violations": spec_errors,
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }

    decls = extract_declarations(source)
    public_decls = [d for d in decls if not d.is_private]
    checked_theorems = list(theorems) if theorems else [d.full_name for d in public_decls]
    if not checked_theorems and not allow_empty_theorems:
        return {
            **base_receipt,
            "status": "FAIL",
            "stage": "declarations",
            "violations": [
                "No public theorem/lemma found to kernel-verify (pass --allow-empty-theorems for helper-only files)."
            ],
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    # Layer 3: Kernel compilation + transitive #print axioms audit
    env = os.environ.copy()
    lean = resolve_lean_tool("lean", env, explicit=lean_bin or env.get("LEAN_BIN"))
    if not lean:
        raise RuntimeError(
            "Lean 4 binary (`lean`) not found on PATH or ELAN_HOME. "
            "Install elan (https://github.com/leanprover/elan) or pass --lean-bin."
        )
    proj = discover_project_dir(target, str(project_dir) if project_dir else None)
    base_lean_path = resolve_lean_path(proj, env, lake_bin=lake_bin)
    if base_lean_path:
        env["LEAN_PATH"] = base_lean_path

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    tmp_dir = Path(tempfile.mkdtemp(prefix="hzm_lean_verify_"))
    try:
        mod_stem = "HzmVerifyCandidate"
        olean_path = tmp_dir / f"{mod_stem}.olean"
        compile_cmd = [lean]
        if not allow_warnings:
            compile_cmd.append("-DwarningAsError=true")
        compile_cmd.extend(["-o", str(olean_path), str(target)])
        try:
            comp = subprocess.run(
                compile_cmd,
                cwd=str(proj or target.parent),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
                encoding="utf-8",
                errors="replace",
                creationflags=flags,
            )
        except subprocess.TimeoutExpired:
            return {
                **base_receipt,
                "status": "FAIL",
                "stage": "compile_timeout",
                "violations": [f"Lean kernel compilation timed out after {timeout_sec}s."],
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }

        combined_compile = "\n".join(x for x in (comp.stdout.strip(), comp.stderr.strip()) if x)
        if comp.returncode != 0 or "declaration uses 'sorry'" in combined_compile:
            return {
                **base_receipt,
                "status": "FAIL",
                "stage": "compile",
                "exit_code": comp.returncode,
                "compiler_output": combined_compile[-4000:],
                "violations": [combined_compile[-2000:] or f"Lean exited with code {comp.returncode}"],
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }

        axioms_by_thm: dict[str, list[str]] = {}
        if checked_theorems:
            check_src = "\n".join([f"import {mod_stem}", *[f"#print axioms {t}" for t in checked_theorems], ""])
            check_file = tmp_dir / "_hzm_check_axioms.lean"
            check_file.write_text(check_src, encoding="utf-8", newline="\n")
            ax_env = env.copy()
            ax_env["LEAN_PATH"] = f"{tmp_dir}{os.pathsep}{base_lean_path}" if base_lean_path else str(tmp_dir)
            try:
                ax_proc = subprocess.run(
                    [lean, str(check_file)],
                    cwd=str(proj or tmp_dir),
                    env=ax_env,
                    capture_output=True,
                    text=True,
                    timeout=min(timeout_sec, 60),
                    check=False,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=flags,
                )
            except subprocess.TimeoutExpired:
                return {
                    **base_receipt,
                    "status": "FAIL",
                    "stage": "axiom_timeout",
                    "violations": ["Lean `#print axioms` check timed out."],
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }
            ax_out = "\n".join(x for x in (ax_proc.stdout.strip(), ax_proc.stderr.strip()) if x)
            if ax_proc.returncode != 0:
                return {
                    **base_receipt,
                    "status": "FAIL",
                    "stage": "axiom_check",
                    "exit_code": ax_proc.returncode,
                    "compiler_output": ax_out[-4000:],
                    "violations": [ax_out[-2000:] or f"`#print axioms` exited with code {ax_proc.returncode}"],
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }
            axioms_by_thm, ax_errors = parse_axiom_output(ax_out, checked_theorems, allowed_axioms)
            if ax_errors:
                return {
                    **base_receipt,
                    "status": "FAIL",
                    "stage": "axiom_policy",
                    "theorems_checked": checked_theorems,
                    "axioms_by_theorem": axioms_by_thm,
                    "violations": ax_errors,
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }

        return {
            **base_receipt,
            "status": "PASS",
            "stage": "verified",
            "project_dir": str(proj) if proj else None,
            "lean_bin": lean,
            "theorems_checked": checked_theorems,
            "axioms_by_theorem": axioms_by_thm,
            "skipped_private": [d.full_name for d in decls if d.is_private],
            "violations": [],
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------


def cmd_probe(args: argparse.Namespace) -> int:
    env = os.environ.copy()
    lean = resolve_lean_tool("lean", env, explicit=args.lean_bin or env.get("LEAN_BIN"))
    lake = resolve_lean_tool("lake", env, explicit=args.lake_bin)
    elan = resolve_lean_tool("elan", env)
    proj = discover_project_dir(Path(args.project_dir or "."), args.project_dir)
    lean_path = resolve_lean_path(proj, env, lake_bin=lake)
    lean_ver = ""
    if lean:
        try:
            proc = subprocess.run(
                [lean, "--version"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            lean_ver = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
        except (OSError, subprocess.SubprocessError):
            lean_ver = ""
    payload = {
        "schema_version": SCHEMA_RECEIPT,
        "ready": bool(lean),
        "lean_bin": lean,
        "lean_version": lean_ver,
        "lake_bin": lake,
        "elan_bin": elan,
        "project_dir": str(proj) if proj else None,
        "lean_path_entries": [p for p in lean_path.split(os.pathsep) if p] if lean_path else [],
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        if lean:
            print(f"[READY] {lean_ver or 'lean'} ({lean})")
            if proj:
                print(f"  project_dir: {proj} ({len(payload['lean_path_entries'])} LEAN_PATH entries)")
        else:
            print("[MISSING] Lean 4 (`lean`) not found on PATH or ELAN_HOME.", file=sys.stderr)
            print("  Install native elan: https://github.com/leanprover/elan", file=sys.stderr)
    return 0 if lean else 1


def cmd_audit_source(args: argparse.Namespace) -> int:
    target = Path(args.file).expanduser().resolve()
    if not target.is_file():
        raise FileNotFoundError(f"Lean file not found: {target}")
    source = target.read_text(encoding="utf-8-sig")
    extra_allow = frozenset(a.strip() for a in (args.allow_axiom or []) if a.strip()) - NEVER_ALLOWED_AXIOMS
    violations = audit_lean_source(
        source,
        allow_axioms=extra_allow,
        allow_native_decide=bool(args.allow_native_decide),
    )
    if args.spec:
        spec_file = Path(args.spec).expanduser().resolve()
        if not spec_file.is_file():
            raise FileNotFoundError(f"Spec file not found: {spec_file}")
        violations.extend(check_spec_lock(source, spec_file.read_text(encoding="utf-8-sig")))
    decls = extract_declarations(source)
    payload = {
        "schema_version": SCHEMA_RECEIPT,
        "status": "PASS" if not violations else "FAIL",
        "file": str(target),
        "declarations": [asdict(d) for d in decls],
        "violations": violations,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    elif not violations:
        print(f"[PASS] Source audit clean: {target.name} ({len(decls)} theorem/lemma declarations)")
    else:
        print(f"[FAIL] Source audit rejected {target.name}:", file=sys.stderr)
        for v in violations:
            print(f"  - {v}", file=sys.stderr)
    return 0 if not violations else 1


def cmd_check(args: argparse.Namespace) -> int:
    res = verify_lean_file(
        Path(args.file),
        project_dir=Path(args.project_dir) if args.project_dir else None,
        spec_path=Path(args.spec) if args.spec else None,
        theorems=args.theorem or None,
        constructive=bool(args.constructive),
        allow_axioms=args.allow_axiom or [],
        allow_native_decide=bool(args.allow_native_decide),
        allow_warnings=bool(args.allow_warnings),
        allow_empty_theorems=bool(args.allow_empty_theorems),
        lean_bin=args.lean_bin,
        lake_bin=args.lake_bin,
        timeout_sec=int(args.timeout),
    )
    if args.json:
        print(json.dumps(res, indent=2))
    elif res["status"] == "PASS":
        n = len(res.get("theorems_checked") or [])
        print(f"[PASS] {Path(res['file']).name}: {n} theorem(s) kernel-verified (0 sorry, standard axioms only, {res['elapsed_ms']}ms)")
    else:
        print(f"[FAIL:{res['stage']}] {Path(res['file']).name}:", file=sys.stderr)
        for v in res.get("violations") or []:
            print(f"  {v}", file=sys.stderr)
    return 0 if res["status"] == "PASS" else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="lean_verify.py",
        description="Strict kernel-backed Lean 4 proof verifier (0 sorry, statement-locked, axiom-audited).",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_probe = sub.add_parser("probe", help="Check Lean 4 toolchain availability and resolved LEAN_PATH.")
    p_probe.add_argument("--project-dir", default=None, help="Optional Lake project directory.")
    p_probe.add_argument("--lean-bin", default=None, help="Explicit path to `lean` binary.")
    p_probe.add_argument("--lake-bin", default=None, help="Explicit path to `lake` binary.")
    p_probe.add_argument("--json", action="store_true")
    p_probe.set_defaults(func=cmd_probe)

    p_aud = sub.add_parser("audit-source", help="Run fast static source hygiene and optional --spec statement lock.")
    p_aud.add_argument("file", help="Candidate .lean file to audit.")
    p_aud.add_argument("--spec", default=None, help="Specification .lean file locking exact theorem statements.")
    p_aud.add_argument("--allow-axiom", action="append", default=[], help="Allowlist an explicit named axiom (repeatable).")
    p_aud.add_argument("--allow-native-decide", action="store_true", help="Permit native_decide.")
    p_aud.add_argument("--json", action="store_true")
    p_aud.set_defaults(func=cmd_audit_source)

    p_chk = sub.add_parser("check", help="Run full fail-closed verification: source audit + spec lock + Lean kernel + #print axioms.")
    p_chk.add_argument("file", help="Candidate .lean file to verify.")
    p_chk.add_argument("--project-dir", default=None, help="Lake project root (auto-discovered upward if omitted).")
    p_chk.add_argument("--spec", default=None, help="Specification .lean file locking exact theorem statements.")
    p_chk.add_argument("--theorem", action="append", default=[], help="Explicit theorem name to axiom-check (repeatable).")
    p_chk.add_argument("--constructive", action="store_true", help="Disallow Classical.choice (propext + Quot.sound only).")
    p_chk.add_argument("--allow-axiom", action="append", default=[], help="Allowlist an explicit named axiom (repeatable).")
    p_chk.add_argument("--allow-native-decide", action="store_true", help="Permit native_decide / Lean.ofReduceBool / Lean.trustCompiler.")
    p_chk.add_argument("--allow-warnings", action="store_true", help="Omit -DwarningAsError=true (sorry still rejected).")
    p_chk.add_argument("--allow-empty-theorems", action="store_true", help="Allow helper files with no public theorems.")
    p_chk.add_argument("--lean-bin", default=None, help="Explicit path to `lean` binary.")
    p_chk.add_argument("--lake-bin", default=None, help="Explicit path to `lake` binary.")
    p_chk.add_argument("--timeout", type=int, default=120, help="Compile timeout in seconds (default 120).")
    p_chk.add_argument("--json", action="store_true")
    p_chk.set_defaults(func=cmd_check)

    return ap


def main(argv: list[str] | None = None) -> int:
    hzm_paths.use_utf8_output()
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        return int(args.func(args))
    except (FileNotFoundError, ValueError, TypeError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
