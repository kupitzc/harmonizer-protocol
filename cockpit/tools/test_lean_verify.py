"""Unit tests for cockpit/tools/lean_verify.py (deterministic, zero external toolchain needed)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import free_swarm
import lean_verify


def test_comment_string_stripping_and_primed_identifiers() -> None:
    src = """
    -- sorry admit axiom unsafe native_decide
    /- outer comment /- nested sorry block -/ still comment with axiom fake : False -/
    /-- docstring mentioning sorry and native_decide -/
    namespace Demo.Inner
    def label : String := "sorry \\"admit\\" axiom"
    theorem foo' (x' : Nat) : x' = x' := rfl
    end Inner
    theorem bar (n : Nat) : n + 0 = n := by omega
    end Demo
    """
    assert lean_verify.audit_lean_source(src) == []
    decls = lean_verify.extract_declarations(src)
    assert [(d.full_name, d.kind, d.is_private) for d in decls] == [
        ("Demo.Inner.foo'", "theorem", False),
        ("Demo.bar", "theorem", False),
    ]


@pytest.mark.parametrize(
    ("bad_snippet", "expected_substr"),
    [
        ("theorem t : True := by sorry\n", "`sorry`"),
        ("theorem t : True := by admit\n", "`admit`"),
        ("axiom cheat : False\n", "axiom cheat"),
        ("theorem t : 1 = 1 := by native_decide\n", "native_decide"),
        ("unsafe def u : Nat := 0\n", "`unsafe`"),
        ("@[implemented_by foo] def bar : Nat := 0\n", "`implemented_by`"),
        ("@[extern \"c_fn\"] opaque ext : Nat\n", "`extern`"),
        ("set_option debug.skipKernelTC true\ntheorem t : True := trivial\n", "debug.skipKernelTC"),
        ("set_option warn.sorry false\ntheorem t : True := trivial\n", "warn.sorry"),
    ],
)
def test_audit_lean_source_rejects_proof_bypasses(bad_snippet: str, expected_substr: str) -> None:
    violations = lean_verify.audit_lean_source(bad_snippet)
    assert violations, f"Expected violation for: {bad_snippet!r}"
    assert any(expected_substr in v for v in violations), violations


def test_allow_axiom_and_native_decide_are_scoped_and_never_allow_sorry() -> None:
    src = """
    namespace Bridge
    axiom schanuel : Prop
    theorem ok : schanuel → schanuel := id
    end Bridge
    """
    assert lean_verify.audit_lean_source(src)  # refused by default
    assert lean_verify.audit_lean_source(src, allow_axioms=frozenset({"Bridge.schanuel"})) == []
    # Allowing Bridge.schanuel does NOT permit an unrelated axiom
    src_extra = src + "\naxiom sneaky : False\n"
    assert any("sneaky" in v for v in lean_verify.audit_lean_source(src_extra, allow_axioms=frozenset({"Bridge.schanuel"})))
    # native_decide allowed only with flag
    nd_src = "theorem t : 1 + 1 = 2 := by native_decide\n"
    assert lean_verify.audit_lean_source(nd_src)
    assert lean_verify.audit_lean_source(nd_src, allow_native_decide=True) == []


def test_spec_lock_catches_statement_and_definition_tampering() -> None:
    spec = """
    namespace SpecDemo
    def TargetProp (n : Nat) : Prop := n + 1 > n
    theorem main_bound (n : Nat) : TargetProp n := by sorry
    end SpecDemo
    """
    # 1. Valid candidate with reformatted whitespace and comments passes cleanly
    valid = """
    namespace SpecDemo
    -- helper definition kept identical
    def TargetProp (n : Nat) : Prop :=
      n + 1 > n
    theorem main_bound
        (n : Nat) : TargetProp n := by
      exact Nat.lt_succ_self n
    end SpecDemo
    """
    assert lean_verify.check_spec_lock(valid, spec) == []

    # 2. Tampering the theorem conclusion to True is rejected
    tampered_thm = """
    namespace SpecDemo
    def TargetProp (n : Nat) : Prop := n + 1 > n
    theorem main_bound (n : Nat) : True := trivial
    end SpecDemo
    """
    errs_thm = lean_verify.check_spec_lock(tampered_thm, spec)
    assert any("Statement mismatch for `SpecDemo.main_bound`" in e for e in errs_thm)

    # 3. Sneakily redefining TargetProp := True is ALSO rejected
    tampered_def = """
    namespace SpecDemo
    def TargetProp (n : Nat) : Prop := True
    theorem main_bound (n : Nat) : TargetProp n := trivial
    end SpecDemo
    """
    errs_def = lean_verify.check_spec_lock(tampered_def, spec)
    assert any("Definition tampered for def `SpecDemo.TargetProp`" in e for e in errs_def)

    # 4. Marking the required theorem private is rejected
    privatized = """
    namespace SpecDemo
    def TargetProp (n : Nat) : Prop := n + 1 > n
    private theorem main_bound (n : Nat) : TargetProp n := by exact Nat.lt_succ_self n
    end SpecDemo
    """
    errs_priv = lean_verify.check_spec_lock(privatized, spec)
    assert any("marked `private`" in e for e in errs_priv)


def test_verify_lean_file_kernel_and_axiom_enforcement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = tmp_path / "Spec.lean"
    spec.write_text("theorem add_zero_r (n : Nat) : n + 0 = n := by sorry\n", encoding="utf-8")
    proof = tmp_path / "Proof.lean"
    proof.write_text("theorem add_zero_r (n : Nat) : n + 0 = n := by omega\n", encoding="utf-8")

    monkeypatch.setattr(lean_verify, "resolve_lean_tool", lambda name, env, explicit=None: "/fake/lean")

    # 1. Clean compile + standard classical axioms -> PASS
    def _mock_ok(cmd, **kwargs):
        if "-o" in cmd:
            assert "-DwarningAsError=true" in cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="'add_zero_r' depends on axioms: [propext, Classical.choice, Quot.sound]\n",
            stderr="",
        )

    monkeypatch.setattr(lean_verify.subprocess, "run", _mock_ok)
    rc_ok = lean_verify.main(["check", str(proof), "--spec", str(spec), "--json"])
    assert rc_ok == 0
    rec_ok = json.loads(capsys.readouterr().out)
    assert rec_ok["status"] == "PASS"
    assert rec_ok["theorems_checked"] == ["add_zero_r"]
    assert rec_ok["axioms_by_theorem"]["add_zero_r"] == ["Classical.choice", "Quot.sound", "propext"]

    # 2. Constructive mode rejects Classical.choice
    rc_con = lean_verify.main(["check", str(proof), "--spec", str(spec), "--constructive", "--json"])
    assert rc_con == 1
    rec_con = json.loads(capsys.readouterr().out)
    assert rec_con["stage"] == "axiom_policy"
    assert any("Classical.choice" in v for v in rec_con["violations"])

    # 3. Macro-obfuscated sorryAx or Lean.ofReduceBool caught at kernel #print axioms layer!
    def _mock_smuggled_sorry(cmd, **kwargs):
        if "-o" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="'add_zero_r' depends on axioms: [propext, sorryAx, Lean.ofReduceBool]\n",
            stderr="",
        )

    monkeypatch.setattr(lean_verify.subprocess, "run", _mock_smuggled_sorry)
    rc_cheat = lean_verify.main(["check", str(proof), "--spec", str(spec), "--json"])
    assert rc_cheat == 1
    rec_cheat = json.loads(capsys.readouterr().out)
    assert rec_cheat["stage"] == "axiom_policy"
    assert any("sorryAx" in v for v in rec_cheat["violations"])
    assert any("Lean.ofReduceBool" in v for v in rec_cheat["violations"])

    # 4. Compiler error returns compact failure at compile stage
    def _mock_compile_err(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Proof.lean:1:44: error: omega failed")

    monkeypatch.setattr(lean_verify.subprocess, "run", _mock_compile_err)
    rc_err = lean_verify.main(["check", str(proof), "--spec", str(spec)])
    assert rc_err == 1
    assert "omega failed" in capsys.readouterr().err


def test_free_swarm_verify_cmd_integration_with_lean_verify(tmp_path: Path) -> None:
    spec = tmp_path / "Spec.lean"
    spec.write_text("theorem id_nat (n : Nat) : n = n := by sorry\n", encoding="utf-8")

    bad_out = tmp_path / "Bad.lean"
    bad_out.write_text("theorem id_nat (n : Nat) : n = n := by sorry\n", encoding="utf-8")
    ok_bad, msg_bad = free_swarm._run_verify_cmd(
        ["{python}", "-B", "{lean_verify}", "audit-source", "{output_file}", "--spec", str(spec)],
        bad_out,
        tmp_path,
    )
    assert ok_bad is False
    assert "sorry" in msg_bad

    good_out = tmp_path / "Good.lean"
    good_out.write_text("theorem id_nat (n : Nat) : n = n := rfl\n", encoding="utf-8")
    ok_good, msg_good = free_swarm._run_verify_cmd(
        ["{python}", "-B", "{lean_verify}", "audit-source", "{output_file}", "--spec", str(spec)],
        good_out,
        tmp_path,
    )
    assert ok_good is True
    assert "[PASS]" in msg_good
