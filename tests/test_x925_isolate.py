"""Cross-platform tests for scripts/spark-x925-isolate.sh using synthetic SYSFS_ROOT/PROC_ROOT."""
from __future__ import annotations

import os
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "spark-x925-isolate.sh"


def _make_fake_grace_tree(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    sysfs = tmp_path / "sys"
    proc = tmp_path / "proc"
    (sysfs / "devices/system/cpu").mkdir(parents=True)
    (sysfs / "devices/system/cpu/present").write_text("0-19\n", encoding="utf-8")
    for c in range(20):
        d = sysfs / f"devices/system/cpu/cpu{c}/cpuidle/state1"
        d.mkdir(parents=True)
        (d / "disable").write_text("0\n", encoding="utf-8")

    proc.mkdir(parents=True)
    (proc / "interrupts").write_text(
        " 101: 0 0 mlx5_comp0@pci:0000:01:00.0\n"
        " 102: 0 0 mlx5_async@pci:0000:01:00.0\n"
        " 103: 0 0 nvme0q6\n"
        " 104: 0 0 nvidia\n"
        " 105: 0 0 nvidia\n"
        " 106: 0 0 nvidia\n",
        encoding="utf-8",
    )
    for irq, aff in ((101, "0-19"), (102, "0-19"), (103, "0-19"), (104, "0-14"), (105, "0-4"), (106, "0-19")):
        d = proc / f"irq/{irq}"
        d.mkdir(parents=True)
        (d / "smp_affinity_list").write_text(aff + "\n", encoding="utf-8")
        (d / "effective_affinity_list").write_text(aff + "\n", encoding="utf-8")
    return sysfs, proc


def test_script_syntax_and_help() -> None:
    r = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    h = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True)
    assert h.returncode == 0 and "--dry-run" in h.stdout


def test_apply_moves_range_0_14_and_0_19_nvidia_irqs_and_reverts(tmp_path: pathlib.Path) -> None:
    sysfs, proc = _make_fake_grace_tree(tmp_path)
    env = {**os.environ, "SYSFS_ROOT": str(sysfs), "PROC_ROOT": str(proc)}

    # Dry-run leaves files untouched.
    dry = subprocess.run(["bash", str(SCRIPT), "--dry-run"], env=env, capture_output=True, text=True)
    assert dry.returncode == 0, dry.stderr
    assert "x925_lpi1_disabled=10/10" in dry.stdout
    assert (sysfs / "devices/system/cpu/cpu5/cpuidle/state1/disable").read_text(encoding="utf-8").strip() == "0"

    # Apply disables LPI-1 on X925 (5-9,15-19), pins mlx5 to A725, restores nvme0q6 -> CPU 5,
    # and moves BOTH irq 104 (0-14 overlaps 5-9!) and irq 106 (0-19), leaving irq 105 (0-4) alone!
    app = subprocess.run(["bash", str(SCRIPT), "--apply"], env=env, capture_output=True, text=True)
    assert app.returncode == 0, app.stderr
    assert "x925_lpi1_disabled=10/10" in app.stdout
    assert "mlx5_irqs_a725=2" in app.stdout
    assert "nvme_irqs_1to1=1" in app.stdout
    assert "nvidia_irqs_off_x925=2" in app.stdout
    assert (sysfs / "devices/system/cpu/cpu5/cpuidle/state1/disable").read_text(encoding="utf-8").strip() == "1"
    assert (sysfs / "devices/system/cpu/cpu0/cpuidle/state1/disable").read_text(encoding="utf-8").strip() == "0"
    assert (proc / "irq/103/smp_affinity_list").read_text(encoding="utf-8").strip() == "5"
    assert (proc / "irq/104/smp_affinity_list").read_text(encoding="utf-8").strip() == "0"
    assert (proc / "irq/105/smp_affinity_list").read_text(encoding="utf-8").strip() == "0-4"
    assert (proc / "irq/106/smp_affinity_list").read_text(encoding="utf-8").strip() == "1"

    st = subprocess.run(["bash", str(SCRIPT), "--status"], env=env, capture_output=True, text=True)
    assert st.returncode == 0 and "x925_lpi1_disabled=10/10" in st.stdout

    rev = subprocess.run(["bash", str(SCRIPT), "--revert"], env=env, capture_output=True, text=True)
    assert rev.returncode == 0 and "x925_lpi1_reenabled=10/10" in rev.stdout
    assert (sysfs / "devices/system/cpu/cpu5/cpuidle/state1/disable").read_text(encoding="utf-8").strip() == "0"


def test_topology_guard_rejects_non_grace_without_force(tmp_path: pathlib.Path) -> None:
    sysfs, proc = _make_fake_grace_tree(tmp_path)
    (sysfs / "devices/system/cpu/present").write_text("0-63\n", encoding="utf-8")
    env = {**os.environ, "SYSFS_ROOT": str(sysfs), "PROC_ROOT": str(proc)}
    r = subprocess.run(["bash", str(SCRIPT), "--dry-run"], env=env, capture_output=True, text=True)
    assert r.returncode == 3 and "expected 20-core Grace topology" in r.stderr
    rf = subprocess.run(["bash", str(SCRIPT), "--dry-run", "--force"], env=env, capture_output=True, text=True)
    assert rf.returncode == 0
