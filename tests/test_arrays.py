# SPDX-License-Identifier: GPL-3.0-or-later
"""The Arrays property: each layer's md array as the kernel sees it, from sysfs."""

from __future__ import annotations

from pathlib import Path

from test_engine import run_engine


def md_member(
    root: Path, md: str, dm: str, name: str, slot: str, state: str, errors: int = 0
) -> None:
    base = root / "sys" / "block" / md / "md" / f"dev-{dm}"
    (root / "sys" / "block" / dm / "dm").mkdir(parents=True, exist_ok=True)
    (root / "sys" / "block" / dm / "dm" / "name").write_text(name + "\n")
    base.mkdir()
    (base / "block").symlink_to(root / "sys" / "block" / dm)
    (base / "slot").write_text(slot + "\n")
    (base / "state").write_text(state + "\n")
    (base / "errors").write_text(f"{errors}\n")


def md_attrs(root: Path, md: str, **values: str) -> None:
    for name, value in values.items():
        (root / "sys" / "block" / md / "md" / name).write_text(value + "\n")


def test_a_healthy_array_lists_its_members_and_nothing_missing(tmp_path: Path) -> None:
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb", "/dev/sdc"])
    root = Path(e.root)
    md_attrs(
        root,
        "md126",
        level="raid5",
        array_state="clean",
        sync_action="idle",
        sync_completed="none",
        consistency_policy="ppl",
    )
    for i in range(3):
        md_member(
            root,
            "md126",
            f"dm-{i}",
            f"tk-d{i + 1}-p2",
            str(i),
            "in_sync",
            errors=2 if i == 1 else 0,
        )
    (a,) = e.arrays()
    assert a["layer"] == 1 and a["device"] == "/dev/md/tk-l1" and a["kernel_name"] == "md126"
    assert a["assembled"] and a["level"] == "raid5" and a["array_state"] == "clean"
    assert a["degraded"] == 0 and a["raid_disks"] == 3
    assert a["sync_action"] == "idle" and a["progress"] is None
    assert a["consistency_policy"] == "ppl"
    assert [m["name"] for m in a["members"]] == ["tk-d1-p2", "tk-d2-p2", "tk-d3-p2"]
    assert a["members"][1]["errors"] == 2
    assert a["missing"] == []


def test_a_rebuilding_array_shows_progress_and_the_faulty_member_as_missing(tmp_path: Path) -> None:
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb", "/dev/sdc"])
    root = Path(e.root)
    md_attrs(root, "md126", degraded="1", sync_action="recover", sync_completed="250 / 1000")
    md_member(root, "md126", "dm-0", "tk-d1-p2", "0", "in_sync")
    md_member(root, "md126", "dm-1", "tk-d2-p2", "none", "faulty")
    md_member(root, "md126", "dm-2", "tk-d3-p2", "2", "in_sync")
    (a,) = e.arrays()
    assert a["degraded"] == 1 and a["sync_action"] == "recover"
    assert a["progress"] == 0.25
    assert a["missing"] == ["tk-d2-p2"]


def test_an_array_that_is_not_assembled_says_so(tmp_path: Path) -> None:
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb", "/dev/sdc"])
    root = Path(e.root)
    (root / "dev" / "md" / "tk-l1").unlink()
    (a,) = e.arrays()
    assert not a["assembled"] and a["kernel_name"] == "" and a["members"] == []
    assert a["degraded"] == 1
    assert a["missing"] == ["tk-d1-p2", "tk-d2-p2", "tk-d3-p2"]


def test_no_pool_no_arrays(tmp_path: Path) -> None:
    assert run_engine(tmp_path).arrays() == []
