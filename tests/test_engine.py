# SPDX-License-Identifier: GPL-3.0-or-later
"""The engine core and the UDisks2 rules, without a bus."""

from __future__ import annotations

import copy
import json
import os
import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest
from fake_runner import FakeRunner, PowerCut

from tamarack.engine import (
    PLAN_LIFETIME,
    Busy,
    Degraded,
    DriveChanged,
    DriveInfo,
    Engine,
    EngineError,
    InvalidArgument,
    LayoutExists,
    LayoutUnreadable,
    NoLayout,
    NoRecentBackup,
    NoSuchDrive,
    NoSuchPlan,
    NotBetweenSteps,
    NotConfirmed,
    NotSupported,
    NoUps,
    OnBattery,
    StalePlan,
    TooManyPlans,
    parse_resume_options,
    validate_device_path,
)
from tamarack.job import Resolution, start
from tamarack.journal import load
from tamarack.layout import Layout, layout_from_plan
from tamarack.planner import make_plan
from tamarack.review import digest, document
from tamarack.udisks import find_details, find_drive

TB = 10**12


class FakeDrives:
    def __init__(self, drives: dict[str, tuple[int, str]]) -> None:
        self.drives = drives
        self.lookups: list[tuple[str, bool]] = []
        self.smart: dict[str, tuple[str, str]] = {}
        self.verdicts: dict[str, dict[str, Any]] = {}

    def present(self, devices: list[str]) -> dict[str, str]:
        return {d: self.drives[d][1] for d in devices if d in self.drives}

    def health(self, devices: list[str]) -> dict[str, tuple[str, str]]:
        return {
            d: self.smart.get(d, ("ok", "")) if d in self.drives else ("missing", "not attached")
            for d in devices
        }

    def details(self, devices: list[str]) -> dict[str, dict[str, Any]]:
        return {
            d: {
                "model": "Disk",
                "serial": self.drives[d][1],
                "size": self.drives[d][0],
                "kind": "hdd",
                "temperature_c": 35,
                "power_on_hours": 1000,
            }
            for d in devices
            if d in self.drives
        }

    def classify(self, devices: list[str] | None = None) -> dict[str, dict[str, Any]]:
        wanted = devices if devices is not None else sorted(self.drives)
        return {
            d: self.verdicts.get(
                d, {"device": d, "verdict": "suggest", "reasons": [], "warnings": []}
            )
            for d in wanted
            if d in self.drives
        }

    def partition_uuids(self, device: str) -> dict[int, str]:
        if device not in self.drives:
            raise NoSuchDrive(f"{device}: no such block device")
        index = sorted(self.drives).index(device)
        return {n: f"0000000{index}-0000-4000-8000-00000000000{n}" for n in range(1, 10)}

    def lookup(self, device: str, unused: bool) -> DriveInfo:
        self.lookups.append((device, unused))
        if device not in self.drives:
            raise NoSuchDrive(f"{device}: no such block device")
        size, identity = self.drives[device]
        return DriveInfo(device, size, identity)


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


DRIVES = {
    "/dev/sda": (4 * TB, "wwn:0x1"),
    "/dev/sdb": (4 * TB, "wwn:0x2"),
    "/dev/sdc": (8 * TB, "serial:C"),
    "/dev/sdd": (8 * TB, "serial:D"),
    "/dev/blank": (4 * TB, ""),
}


def engine(tmp_path: Path, layout_of: list[str] | None = None, **kw: Any) -> Engine:
    if layout_of:
        plan = make_plan(
            [DRIVES[d][0] for d in layout_of], layout_of, [DRIVES[d][1] for d in layout_of]
        )
        (tmp_path / "layout.json").write_text(layout_from_plan(plan).to_json())
    return Engine(str(tmp_path), FakeDrives(dict(DRIVES)), clock=kw.pop("clock", Clock()), **kw)


# --- device paths ------------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["/dev/sda", "/dev/nvme0n1", "/dev/disk/by-id/ata-WDC_WD40EFRX-68N32N0_WD-WCC7K1"]
)
def test_device_paths_accepted(path: str) -> None:
    assert validate_device_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "sda",
        "/dev/",
        "/dev/../etc/passwd",
        "/dev//sda",
        "/dev/sda/",
        "/etc/passwd",
        "/dev/a b",
        "/dev/sda\n",
        "/dev/" + "x" * 300,
        "/dev/./sda",
    ],
)
def test_device_paths_refused(path: str) -> None:
    with pytest.raises(InvalidArgument):
        validate_device_path(path)


# --- planning ----------------------------------------------------------------


def test_create_plan_is_stored_with_digest_and_expiry(tmp_path: Path) -> None:
    clock = Clock()
    e = engine(tmp_path, clock=clock)
    plan = e.plan_create(["/dev/sda", "/dev/sdb", "/dev/sdc"])
    expected = document(
        make_plan(
            [4 * TB, 4 * TB, 8 * TB],
            ["/dev/sda", "/dev/sdb", "/dev/sdc"],
            ["wwn:0x1", "wwn:0x2", "serial:C"],
        )
    )
    assert plan.digest == digest(expected)
    assert plan.erases == ["/dev/sda", "/dev/sdb", "/dev/sdc"]
    assert plan.expires_at == int(clock.now) + PLAN_LIFETIME
    assert plan.steps[0][0] == "Partition each drive"
    assert plan.steps[0][2][0] == "parted --script /dev/sda mklabel gpt"
    assert plan.summary["after"]["drive_failures_tolerated"] == 1
    assert e.drives.lookups == [(d, True) for d in ("/dev/sda", "/dev/sdb", "/dev/sdc")]  # type: ignore[attr-defined]


def test_plans_expire(tmp_path: Path) -> None:
    clock = Clock()
    e = engine(tmp_path, clock=clock)
    plan = e.plan_create(["/dev/sda"])
    clock.now += PLAN_LIFETIME - 1
    assert e.plan_ids() == [plan.id]
    clock.now += 1
    assert e.plan_ids() == []
    with pytest.raises(NoSuchPlan):
        e.plan(plan.id)


def test_discard_and_plan_limit(tmp_path: Path) -> None:
    e = engine(tmp_path)
    plans = [e.plan_create(["/dev/sda"]) for _ in range(16)]
    with pytest.raises(TooManyPlans):
        e.plan_create(["/dev/sda"])
    e.discard(plans[0].id)
    assert e.plan_create(["/dev/sda"]).id == 17
    with pytest.raises(NoSuchPlan):
        e.discard(plans[0].id)


def test_create_refused_when_a_layout_exists(tmp_path: Path) -> None:
    with pytest.raises(LayoutExists):
        engine(tmp_path, ["/dev/sda", "/dev/sdb"]).plan_create(["/dev/sdc"])


def test_change_refused_without_a_layout(tmp_path: Path) -> None:
    with pytest.raises(NoLayout):
        engine(tmp_path).plan_add("/dev/sdc")


def test_unreadable_layout_blocks_all_planning(tmp_path: Path) -> None:
    (tmp_path / "layout.json").write_text("{not json")
    e = engine(tmp_path)
    for attempt in (lambda: e.plan_create(["/dev/sda"]), lambda: e.plan_add("/dev/sda")):
        with pytest.raises(LayoutUnreadable):
            attempt()


def test_add_plan(tmp_path: Path) -> None:
    e = engine(tmp_path, ["/dev/sda", "/dev/sdb"])
    plan = e.plan_add("/dev/sdc")
    assert plan.kind.value == "add"
    assert plan.erases == ["/dev/sdc"]
    assert plan.summary["before"]["drives"] == ["/dev/sda", "/dev/sdb"]
    assert e.usable_bytes > 0 and e.drive_failures_tolerated == 1
    assert '"tamarack-layout"' in e.layout_json


def test_replace_checks_the_old_drive_is_the_one_in_the_layout(tmp_path: Path) -> None:
    e = engine(tmp_path, ["/dev/sda", "/dev/sdb", "/dev/sdc"])
    plan = e.plan_replace("/dev/sdb", "/dev/sdd")
    assert plan.kind.value == "replace"
    assert ("/dev/sdb", False) in e.drives.lookups  # type: ignore[attr-defined]
    e.drives.drives["/dev/sdb"] = (4 * TB, "wwn:0xother")  # type: ignore[attr-defined]
    with pytest.raises(DriveChanged):
        e.plan_replace("/dev/sdb", "/dev/sdd")


def test_rebuild_does_not_need_the_failed_drive(tmp_path: Path) -> None:
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb", "/dev/sdc"])
    md_members(e, missing=["/dev/sdb"])
    del e.drives.drives["/dev/sdb"]  # type: ignore[attr-defined]
    plan = e.plan_rebuild("/dev/sdb", "/dev/sdd")
    assert plan.kind.value == "rebuild"


@pytest.mark.parametrize(
    ("call", "error"),
    [
        (lambda e: e.plan_add("/dev/nope"), NoSuchDrive),
        (lambda e: e.plan_add("/dev/blank"), NoSuchDrive),
        (lambda e: e.plan_add("/dev/../sdc"), InvalidArgument),
        (lambda e: e.plan_add("/dev/sda"), InvalidArgument),
        (lambda e: e.plan_replace("/dev/sdz", "/dev/sdd"), InvalidArgument),
        (lambda e: e.plan_rebuild("/dev/sda", "/dev/sda"), InvalidArgument),
    ],
)
def test_planning_errors(tmp_path: Path, call: Any, error: type[Exception]) -> None:
    with pytest.raises(error):
        call(engine(tmp_path, ["/dev/sda", "/dev/sdb"]))


def test_unfinished_job_makes_the_engine_busy(tmp_path: Path) -> None:
    e = engine(tmp_path, ["/dev/sda", "/dev/sdb"])
    assert e.state == "idle"
    plan = e.plan_add("/dev/sdc")
    (tmp_path / "jobs").mkdir()
    start(
        plan.document, "1", str(tmp_path / "jobs" / "1.jsonl"), FakeRunner(), gate=lambda n: "stop"
    )
    assert e.state == "paused" and e.unfinished_jobs() == ["1"]
    with pytest.raises(Busy, match="job 1"):
        e.plan_add("/dev/sdd")


def test_unreadable_journal_counts_as_unfinished(tmp_path: Path) -> None:
    (tmp_path / "jobs").mkdir()
    (tmp_path / "jobs" / "3.jsonl").write_text("garbage\n")
    (tmp_path / "jobs" / "notes.txt").write_text("ignored")
    assert engine(tmp_path).unfinished_jobs() == ["3"]


# --- status ------------------------------------------------------------------


def test_degraded_layers_from_sysfs(tmp_path: Path) -> None:
    state, root = tmp_path / "state", tmp_path / "root"
    state.mkdir()
    e = engine(state, ["/dev/sda", "/dev/sdb", "/dev/sdc", "/dev/sdd"], root=str(root))
    (root / "dev" / "md").mkdir(parents=True)
    assert e.degraded_layers() == [1, 2]  # nothing assembled
    for layer, md, missing in ((1, "md127", "0"), (2, "md126", "1")):
        os.symlink(f"../{md}", root / "dev" / "md" / f"tk-l{layer}")
        (root / "dev" / md).touch()
        (root / "sys" / "block" / md / "md").mkdir(parents=True)
        (root / "sys" / "block" / md / "md" / "degraded").write_text(missing + "\n")
    assert e.degraded_layers() == [2] and e.degraded


def test_last_backup_confirmed(tmp_path: Path) -> None:
    e = engine(tmp_path)
    assert e.last_backup_confirmed == 0
    (tmp_path / "backup-confirmed").write_text("1800000000\n")
    assert e.last_backup_confirmed == 1_800_000_000
    (tmp_path / "backup-confirmed").write_text("soon")
    assert e.last_backup_confirmed == 0


def test_on_battery_comes_from_the_source(tmp_path: Path) -> None:
    assert engine(tmp_path, on_battery=lambda: True).on_battery


# --- UDisks2 rules -----------------------------------------------------------

B, D, P, F = (
    "org.freedesktop.UDisks2.Block",
    "org.freedesktop.UDisks2.Drive",
    "org.freedesktop.UDisks2.Partition",
    "org.freedesktop.UDisks2.Filesystem",
)


def udisks(**extra: Any) -> dict[str, Any]:
    sda = "/org/freedesktop/UDisks2/block_devices/sda"
    objects: dict[str, Any] = {
        "/org/freedesktop/UDisks2/drives/WDC_1": {
            D: {"WWN": "0x50014EE2B1C2D3E4", "Serial": "WD-1", "Size": 4 * TB}
        },
        sda: {
            B: {
                "Device": b"/dev/sda\0",
                "Symlinks": [
                    b"/dev/disk/by-id/ata-WDC_1\0",
                    b"/dev/disk/by-id/wwn-0x50014ee2b1c2d3e4\0",
                ],
                "Size": 4 * TB,
                "Drive": "/org/freedesktop/UDisks2/drives/WDC_1",
                "ReadOnly": False,
                "MDRaidMember": "/",
            }
        },
        f"{sda}1": {
            B: {"Device": list(b"/dev/sda1\0"), "Drive": "/org/freedesktop/UDisks2/drives/WDC_1"},
            P: {"Table": sda, "Number": 1},
            F: {"MountPoints": extra.get("mounts", [])},
        },
        "/org/freedesktop/UDisks2/block_devices/md127": {
            B: {"Device": b"/dev/md127\0", "Drive": "/", "Size": TB}
        },
    }
    return objects


def test_udisks_finds_a_drive_by_symlink() -> None:
    info = find_drive(udisks(), "/dev/disk/by-id/ata-WDC_1", unused=True)
    assert info == DriveInfo("/dev/disk/by-id/ata-WDC_1", 4 * TB, "wwn:0x50014ee2b1c2d3e4")


@pytest.mark.parametrize(
    ("device", "objects", "message"),
    [
        ("/dev/sdq", udisks(), "no such block device"),
        ("/dev/sda1", udisks(), "is a partition"),
        ("/dev/md127", udisks(), "not a physical drive"),
        ("/dev/sda", udisks(mounts=[b"/boot\0"]), "/dev/sda1 has a mounted file system"),
    ],
)
def test_udisks_refusals(device: str, objects: dict[str, Any], message: str) -> None:
    with pytest.raises((NoSuchDrive, InvalidArgument), match=message):
        find_drive(objects, device, unused=True)


def test_udisks_in_use_rules_only_apply_to_drives_to_be_erased() -> None:
    objects = udisks(mounts=[b"/srv\0"])
    assert find_drive(objects, "/dev/sda", unused=False).identity == "wwn:0x50014ee2b1c2d3e4"


@pytest.mark.parametrize(
    ("iface", "props", "message"),
    [
        (B, {"MDRaidMember": "/org/freedesktop/UDisks2/mdraid/x"}, "md array"),
        ("org.freedesktop.UDisks2.Swapspace", {"Active": True}, "swap"),
        ("org.freedesktop.UDisks2.Encrypted", {"CleartextDevice": "/o/dm_0"}, "encrypted"),
        ("org.freedesktop.UDisks2.PhysicalVolume", {}, "LVM"),
    ],
)
def test_udisks_other_uses(iface: str, props: dict[str, Any], message: str) -> None:
    objects = udisks()
    sda = objects["/org/freedesktop/UDisks2/block_devices/sda"]
    sda.setdefault(iface, {}).update(props)
    with pytest.raises(InvalidArgument, match=message):
        find_drive(objects, "/dev/sda", unused=True)


# --- executing ---------------------------------------------------------------

CONFIRM_ALL = {"no-ups": True}


def healthy_sysfs(root: Path, layers: int) -> None:
    for layer in range(1, layers + 1):
        md = f"md{127 - layer}"
        (root / "dev" / "md").mkdir(parents=True, exist_ok=True)
        os.symlink(f"../{md}", root / "dev" / "md" / f"tk-l{layer}")
        (root / "dev" / md).touch()
        (root / "sys" / "block" / md / "md").mkdir(parents=True)
        (root / "sys" / "block" / md / "md" / "degraded").write_text("0\n")


def md_members(
    e: Engine,
    missing: Iterable[str] = (),
    faulty: Iterable[str] = (),
    spare: Iterable[str] = (),
    inactive: Iterable[int] = (),
) -> None:
    """Write each layer's md members to the fake sysfs, replacing any there.

    Every member is in sync except those on the drives named: ``missing``
    (md no longer lists them), ``faulty`` (listed, marked faulty, as md
    leaves a pulled drive) and ``spare`` (listed, still being rebuilt).
    Layers in ``inactive`` are assembled but not running.
    """
    assert e.layout is not None
    root = Path(e.root)
    missing, faulty, spare = set(missing), set(faulty), set(spare)
    for layer in e.layout.layers:
        base = root / "sys" / "block" / f"md{127 - layer.index}" / "md"
        for old in base.glob("dev-*"):
            shutil.rmtree(old)
        short = 0
        for i, m in enumerate(layer.members):
            device = e.layout.drives[m.drive].device
            state = "faulty" if device in faulty else "spare" if device in spare else "in_sync"
            short += state != "in_sync" or device in missing
            if device in missing:
                continue
            dm = f"dm-{layer.index * 10 + i}"
            (root / "sys" / "block" / dm / "dm").mkdir(parents=True, exist_ok=True)
            (root / "sys" / "block" / dm / "dm" / "name").write_text(
                f"tk-d{m.drive + 1}-p{m.partition}\n"
            )
            (base / f"dev-{dm}").mkdir()
            (base / f"dev-{dm}" / "block").symlink_to(root / "sys" / "block" / dm)
            (base / f"dev-{dm}" / "state").write_text(state + "\n")
        (base / "degraded").write_text(f"{short}\n")
        (base / "array_state").write_text("inactive\n" if layer.index in inactive else "clean\n")


def attached(e: Engine, *devices: str) -> None:
    """UDisks2 reports exactly these drives, each with its identity from DRIVES."""
    fake: Any = e.drives
    fake.drives = {d: fake.drives[d] for d in devices}
    fake.verdicts = {
        d: {
            "device": d,
            "verdict": "suggest",
            "reasons": [],
            "warnings": [],
            "identity": fake.drives[d][1],
        }
        for d in devices
    }


def run_engine(tmp_path: Path, layout_of: list[str] | None = None, **kw: Any) -> Engine:
    state = tmp_path / "state"
    state.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    kw.setdefault("runner", FakeRunner())
    e = engine(state, layout_of, root=str(root), **kw)
    if e.layout:
        healthy_sysfs(root, len(e.layout.layers))
    return e


def opts(plan: Any, **extra: Any) -> dict[str, Any]:
    return {"confirm-erase": list(plan.erases), **CONFIRM_ALL, **extra}


def test_execute_needs_a_runner(tmp_path: Path) -> None:
    e = run_engine(tmp_path, runner=None)
    plan = e.plan_create(["/dev/sda"])
    with pytest.raises(NotSupported):
        e.authorize_execute(plan.id, plan.digest, opts(plan))


def test_execute_a_create_plan(tmp_path: Path) -> None:
    e = run_engine(tmp_path)
    plan = e.plan_create(["/dev/sda", "/dev/sdb"])
    action, details = e.authorize_execute(plan.id, plan.digest, opts(plan))
    assert action == "io.github.theronconrey.tamarack.create"
    assert details == {"kind": "create", "erases": "/dev/sda /dev/sdb"}
    run = e.execute(plan.id, plan.digest, opts(plan))
    assert run.job_id == "1" and e.state == "running"
    with pytest.raises(Busy):
        e.plan_create(["/dev/sdc"])
    report = run.run()
    assert report.state == "completed"
    # The journal is closed but the layout is not recorded yet: a client that
    # was told "completed" here would read the old layout and boot lines.
    assert e.layout is None and e.job_status("1").state == "running"
    assert e.job_finished("1", report) == report
    assert e.state == "idle" and e.layout is not None
    assert [d.device for d in e.layout.drives] == ["/dev/sda", "/dev/sdb"]
    assert e.plan_ids() == []  # the plan was used up
    assert e.job_status("1").state == "completed"
    assert e.job_ids() == ["1"]


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda e, p: ("sha256:other", opts(p)), StalePlan),
        (lambda e, p: (p.digest, {"confirm-erase": ["/dev/sda"], "no-ups": True}), NotConfirmed),
        (lambda e, p: (p.digest, {"no-ups": True}), NotConfirmed),
        (lambda e, p: (p.digest, opts(p, surprise=1)), InvalidArgument),
        (lambda e, p: (p.digest, {"confirm-erase": list(p.erases)}), NoUps),
    ],
)
def test_execute_refusals(tmp_path: Path, change: Any, error: type[Exception]) -> None:
    e = run_engine(tmp_path)
    plan = e.plan_create(["/dev/sda", "/dev/sdb"])
    plan_digest, options = change(e, plan)
    with pytest.raises(error):
        e.execute(plan.id, plan_digest, options)
    assert e.runner.calls == []  # type: ignore[union-attr]


def test_layout_changed_since_planning(tmp_path: Path) -> None:
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb"])
    plan = e.plan_add("/dev/sdc")
    other = make_plan([4 * TB, 4 * TB], ["/dev/sda", "/dev/sdb"], ["wwn:0x1", "wwn:0x2"])
    changed = layout_from_plan(other).to_dict()
    changed["layers"][0]["slice_bytes"] -= 1 << 20
    (Path(e.state_dir) / "layout.json").write_text(json.dumps(changed))
    e.reload()
    with pytest.raises(StalePlan, match="layout changed"):
        e.execute(plan.id, plan.digest, opts(plan))


def test_drive_swapped_after_planning(tmp_path: Path) -> None:
    e = run_engine(tmp_path)
    plan = e.plan_create(["/dev/sda", "/dev/sdb"])
    e.drives.drives["/dev/sdb"] = (4 * TB, "wwn:0xbeef")  # type: ignore[attr-defined]
    with pytest.raises(DriveChanged, match="/dev/sdb"):
        e.execute(plan.id, plan.digest, opts(plan))


def test_on_battery_refuses_execute(tmp_path: Path) -> None:
    e = run_engine(tmp_path, on_battery=lambda: True)
    plan = e.plan_create(["/dev/sda"])
    with pytest.raises(OnBattery):
        e.execute(plan.id, plan.digest, opts(plan))


def test_a_ups_makes_no_ups_unnecessary(tmp_path: Path) -> None:
    e = run_engine(tmp_path, ups_present=lambda: True)
    plan = e.plan_create(["/dev/sda"])
    e.execute(plan.id, plan.digest, {"confirm-erase": ["/dev/sda"]})


def test_changes_need_a_recent_backup(tmp_path: Path) -> None:
    clock = Clock()
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb"], clock=clock)
    plan = e.plan_add("/dev/sdc")
    action, _ = e.authorize_execute(plan.id, plan.digest, opts(plan))
    assert action == "io.github.theronconrey.tamarack.add-drive"
    with pytest.raises(NoRecentBackup):
        e.execute(plan.id, plan.digest, opts(plan))
    e.confirm_backup()
    clock.now += 7 * 24 * 3600 + 1
    plan = e.plan_add("/dev/sdc")
    with pytest.raises(NoRecentBackup):
        e.execute(plan.id, plan.digest, opts(plan))
    e.confirm_backup()
    assert e.execute(plan.id, plan.digest, opts(plan)).job_id == "1"
    assert stat_mode(Path(e.state_dir) / "backup-confirmed") == 0o644


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def test_degraded_arrays_block_everything_but_their_rebuild(tmp_path: Path) -> None:
    # 4+4+8+8 TB: layer 1 spans all four drives, layer 2 only the 8 TB pair.
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb", "/dev/sdc", "/dev/sdd"])
    e.confirm_backup()
    sysfs = Path(e.root) / "sys" / "block"
    md_members(e, missing=["/dev/sdb"])  # layer 1 is degraded; layer 2 is not on sdb
    drives = e.drives.drives  # type: ignore[attr-defined]
    drives["/dev/sde"] = (8 * TB, "wwn:0xe")
    upgrade = e.plan_replace("/dev/sda", "/dev/sde")
    with pytest.raises(Degraded, match="layer 1"):
        e.execute(upgrade.id, upgrade.digest, opts(upgrade))
    del drives["/dev/sdb"]
    rebuild = e.plan_rebuild("/dev/sdb", "/dev/sde")
    (sysfs / "md125" / "md" / "degraded").write_text("1\n")  # layer 2: not on sdb
    with pytest.raises(Degraded):
        e.execute(rebuild.id, rebuild.digest, opts(rebuild))
    (sysfs / "md125" / "md" / "degraded").write_text("0\n")
    assert e.execute(rebuild.id, rebuild.digest, opts(rebuild)).job_id == "1"


FOUR = ["/dev/sda", "/dev/sdb", "/dev/sdc", "/dev/sdd"]  # layer 1: all; layer 2: sdc, sdd


def rebuild_engine(tmp_path: Path) -> Engine:
    e = run_engine(tmp_path, FOUR)
    e.confirm_backup()
    e.drives.drives["/dev/sde"] = (8 * TB, "wwn:0xe")  # type: ignore[attr-defined]
    return e


def test_rebuild_refuses_a_drive_other_than_the_one_md_lacks(tmp_path: Path) -> None:
    # md kicked sdb; the owner names sda. Failing sda too would lose layer 1.
    e = rebuild_engine(tmp_path)
    md_members(e, faulty=["/dev/sdb"])
    with pytest.raises(Degraded, match="without /dev/sdb.*Rebuild /dev/sdb instead"):
        e.plan_rebuild("/dev/sda", "/dev/sde")
    assert e.plan_rebuild("/dev/sdb", "/dev/sde").kind.value == "rebuild"


def test_rebuild_refuses_a_drive_that_is_attached_and_in_sync(tmp_path: Path) -> None:
    e = rebuild_engine(tmp_path)
    md_members(e)
    attached(e, *FOUR, "/dev/sde")
    with pytest.raises(InvalidArgument, match="has not failed.*replace it"):
        e.plan_rebuild("/dev/sdc", "/dev/sde")


def test_rebuild_allows_a_pulled_drive_md_has_not_noticed(tmp_path: Path) -> None:
    # Nothing has been written since the pull, so md still shows it in sync.
    e = rebuild_engine(tmp_path)
    md_members(e)
    attached(e, "/dev/sda", "/dev/sdb", "/dev/sdd", "/dev/sde")
    plan = e.plan_rebuild("/dev/sdc", "/dev/sde")
    assert e.execute(plan.id, plan.digest, opts(plan)).job_id == "1"


def test_rebuild_allows_an_attached_drive_md_failed_in_one_layer(tmp_path: Path) -> None:
    # sdc is in both layers; md failed it in layer 1 only. It may go from both.
    e = rebuild_engine(tmp_path)
    md_members(e)
    base = Path(e.root) / "sys" / "block" / "md126" / "md"
    sdc = next(d for d in base.glob("dev-*") if "tk-d3-" in (d / "block/dm/name").read_text())
    (sdc / "state").write_text("faulty\n")
    (base / "degraded").write_text("1\n")
    attached(e, *FOUR, "/dev/sde")
    assert e.plan_rebuild("/dev/sdc", "/dev/sde").kind.value == "rebuild"


def test_a_member_still_rebuilding_is_not_redundancy(tmp_path: Path) -> None:
    e = rebuild_engine(tmp_path)
    md_members(e, spare=["/dev/sdb"])
    with pytest.raises(Degraded, match="without /dev/sdb"):
        e.plan_rebuild("/dev/sda", "/dev/sde")


def test_rebuild_refuses_a_layer_that_is_not_running(tmp_path: Path) -> None:
    e = rebuild_engine(tmp_path)
    md_members(e, missing=["/dev/sdb"], inactive=[1])
    with pytest.raises(Degraded, match="layer 1 is not running"):
        e.plan_rebuild("/dev/sdb", "/dev/sde")
    shutil.rmtree(Path(e.root) / "sys" / "block" / "md126")  # not assembled at all
    with pytest.raises(Degraded, match="layer 1 is not running"):
        e.plan_rebuild("/dev/sdb", "/dev/sde")


def test_rebuild_is_checked_again_at_execute(tmp_path: Path) -> None:
    e = rebuild_engine(tmp_path)
    md_members(e, faulty=["/dev/sdb"])
    plan = e.plan_rebuild("/dev/sdb", "/dev/sde")
    # Before Execute, sdb is re-added and sda drops out instead.
    md_members(e, faulty=["/dev/sda"])
    with pytest.raises(Degraded, match="without /dev/sda"):
        e.execute(plan.id, plan.digest, opts(plan))
    # Or sdb simply came back whole: nothing has failed any more.
    md_members(e)
    attached(e, *FOUR, "/dev/sde")
    with pytest.raises(InvalidArgument, match="has not failed"):
        e.execute(plan.id, plan.digest, opts(plan))
    md_members(e, faulty=["/dev/sdb"])
    assert e.execute(plan.id, plan.digest, opts(plan)).job_id == "1"


def test_double_parity_layers_allow_a_second_rebuild_but_not_a_third(tmp_path: Path) -> None:
    # The planners don't make RAID6 layouts yet; the rule must be ready for them.
    e = rebuild_engine(tmp_path)
    assert e.layout is not None
    raid6 = e.layout.to_dict()
    raid6["layers"][0]["level"] = "raid6"
    six = Layout.from_dict(raid6)
    e._layout = six
    md_members(e, faulty=["/dev/sda", "/dev/sdb"])
    assert e._rebuild_refusal(six, "/dev/sda") is None
    assert e._rebuild_refusal(six, "/dev/sdb") is None
    assert isinstance(e._rebuild_refusal(six, "/dev/sdc"), Degraded)


def test_gate_pauses_for_battery_and_resume_finishes(tmp_path: Path) -> None:
    battery = {"on": False}
    runner = FakeRunner(cut=lambda i, a: (i == 2 and battery.update(on=True)) or False)
    e = run_engine(tmp_path, runner=runner, on_battery=lambda: battery["on"])
    plan = e.plan_create(["/dev/sda", "/dev/sdb"])
    report = e.execute(plan.id, plan.digest, opts(plan)).run()
    assert report.state == "paused" and "battery" in report.message
    e.job_finished("1", report)
    assert e.state == "paused" and e.active_job == "1"
    assert e.job_status("1").state == "paused"
    with pytest.raises(Busy):
        e.plan_create(["/dev/sdc"])
    battery["on"] = True
    with pytest.raises(OnBattery):
        e.resume_job("1", {})
    battery["on"] = False
    runner.cut = None
    assert e.authorize_resume("1", {}) == "io.github.theronconrey.tamarack.resume"
    report = e.resume_job("1", {}).run()
    assert report.state == "completed"
    e.job_finished("1", report)
    assert e.layout is not None


def test_cancel_running_job_stops_at_next_step(tmp_path: Path) -> None:
    holder: dict[str, Any] = {}
    runner = FakeRunner(cut=lambda i, a: i == 0 and holder["e"].cancel_job("1") is not None)
    e = run_engine(tmp_path, runner=runner)
    holder["e"] = e
    plan = e.plan_create(["/dev/sda", "/dev/sdb"])
    report = e.execute(plan.id, plan.digest, opts(plan)).run()
    assert report.state == "paused" and report.message == "cancel requested"
    final = e.job_finished("1", report)
    assert final is not None and final.state == "cancelled"
    assert e.layout is None and e.state == "idle"


def test_cancel_inside_a_step_is_refused(tmp_path: Path) -> None:
    from fake_runner import PowerCut

    e = run_engine(tmp_path, runner=FakeRunner(cut=lambda i, a: i == 1))
    plan = e.plan_create(["/dev/sda"])
    run = e.execute(plan.id, plan.digest, opts(plan))
    with pytest.raises(PowerCut):
        run.run()
    e.job_finished("1", None)
    with pytest.raises(NotBetweenSteps):
        e.cancel_job("1")
    assert e.authorize_cancel("1") == "io.github.theronconrey.tamarack.cancel"


def test_reattach_only_picks_up_an_interrupted_wait(tmp_path: Path) -> None:
    from fake_runner import PowerCut

    e = run_engine(tmp_path, ["/dev/sda"])
    e.confirm_backup()
    plan = e.plan_add("/dev/sdb")
    commands = [tuple(c["argv"]) for s in plan.document["steps"] for c in s["commands"]]
    wait = next(i for i, a in enumerate(commands) if a[:2] == ("mdadm", "--wait"))
    e.runner = FakeRunner(cut=lambda i, a: i == wait)
    with pytest.raises(PowerCut):
        e.execute(plan.id, plan.digest, opts(plan)).run()
    e.job_finished("1", None)
    assert load(str(Path(e.state_dir) / "jobs" / "1.jsonl")).in_doubt
    e.runner = FakeRunner()
    (run,) = e.reattach_runs()
    assert e.job_status("1").state == "waiting"
    report = run.run()
    assert report.state == "paused" and e.runner.calls == [commands[wait]]  # type: ignore[attr-defined]
    e.job_finished("1", report)
    assert e.reattach_runs() == []


def test_a_retired_drive_may_be_pulled(tmp_path: Path) -> None:
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb", "/dev/sdc", "/dev/sdd"])
    e.confirm_backup()
    e.drives.drives["/dev/sde"] = (8 * TB, "wwn:0xe")  # type: ignore[attr-defined]
    plan = e.plan_replace("/dev/sda", "/dev/sde")
    titles = [s["title"] for s in plan.document["steps"]]
    retire = titles.index("Take the old drive out of the pool")
    after_retire = sum(len(s["commands"]) for s in plan.document["steps"][: retire + 1])
    drives = e.drives.drives  # type: ignore[attr-defined]
    e.runner = FakeRunner(
        cut=lambda i, a: i == after_retire - 1 and drives.pop("/dev/sda") and False
    )
    report = e.execute(plan.id, plan.digest, opts(plan)).run()
    assert report.state == "completed", report.message


def test_a_replace_journaled_before_the_rename_still_lets_the_old_drive_go(tmp_path: Path) -> None:
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb", "/dev/sdc", "/dev/sdd"])
    e.drives.drives["/dev/sde"] = (8 * TB, "wwn:0xe")  # type: ignore[attr-defined]
    doc = copy.deepcopy(e.plan_replace("/dev/sda", "/dev/sde").document)
    titles = [s["title"] for s in doc["steps"]]
    retire = titles.index("Take the old drive out of the pool")
    doc["steps"][retire]["title"] = "Retire the old drive"  # as journaled before Dec 2026
    e.drives.drives.pop("/dev/sda")  # type: ignore[attr-defined]
    gate, _ = e._checks("9", doc)
    assert gate(retire + 2) is None  # after retiring, the old drive may be gone
    assert gate(retire + 1) is not None and "/dev/sda" in str(gate(retire + 1))


def test_a_missing_drive_pauses_the_job(tmp_path: Path) -> None:
    e = run_engine(tmp_path)
    plan = e.plan_create(["/dev/sda", "/dev/sdb"])
    drives = e.drives.drives  # type: ignore[attr-defined]
    e.runner = FakeRunner(cut=lambda i, a: i == 0 and drives.pop("/dev/sdb") and False)
    report = e.execute(plan.id, plan.digest, opts(plan)).run()
    assert report.state == "paused" and "/dev/sdb is missing" in report.message


def cut_in_step_one(tmp_path: Path, at: int = 0) -> tuple[Engine, list[tuple[str, ...]]]:
    """A create plan on sda and sdb, power cut during command ``at`` of step 1.

    The first command is ``parted mklabel``, which resume simply runs again.
    """
    e = run_engine(tmp_path, runner=FakeRunner(cut=lambda i, a: i == at))
    plan = e.plan_create(["/dev/sda", "/dev/sdb"])
    planned = [tuple(c["argv"]) for s in plan.document["steps"] for c in s["commands"]]
    assert len(plan.document["steps"][0]["commands"]) > at + 1
    with pytest.raises(PowerCut):
        e.execute(plan.id, plan.digest, opts(plan)).run()
    e.job_finished("1", None)
    e.runner = FakeRunner()
    return e, planned


def test_resume_after_a_power_cut_refuses_a_path_that_is_now_another_drive(
    tmp_path: Path,
) -> None:
    # The review's case: cut while partitioning, and at the next boot /dev/sdb
    # is a different drive. Resume must not re-run parted on it.
    e, planned = cut_in_step_one(tmp_path)
    drives = e.drives.drives  # type: ignore[attr-defined]
    drives["/dev/sdb"], drives["/dev/sdc"] = drives["/dev/sdc"], drives["/dev/sdb"]
    with pytest.raises(DriveChanged, match="/dev/sdb is now serial:C") as refused:
        e.resume_job("1", {})
    assert "make a new plan" not in str(refused.value) and "abandon" in str(refused.value)
    assert e.runner.calls == []  # type: ignore[union-attr]
    assert e.state == "paused" and e.active_job == "1"
    # With the drives back where they were, it finishes.
    drives["/dev/sdb"], drives["/dev/sdc"] = drives["/dev/sdc"], drives["/dev/sdb"]
    report = e.resume_job("1", {}).run()
    assert report.state == "completed"
    assert e.runner.calls == planned  # type: ignore[union-attr]


def test_a_drive_that_moves_during_resume_stops_the_rest_of_the_step(tmp_path: Path) -> None:
    e, planned = cut_in_step_one(tmp_path)
    drives = e.drives.drives  # type: ignore[attr-defined]
    # Resume starts with the drives right; sdb goes while the rerun command runs.
    e.runner = FakeRunner(cut=lambda i, a: i == 0 and drives.pop("/dev/sdb") and False)
    report = e.resume_job("1", {}).run()
    assert report.state == "paused" and "/dev/sdb is missing" in report.message
    assert e.runner.calls == [planned[0]]
    e.job_finished("1", report)
    assert load(str(Path(e.state_dir) / "jobs" / "1.jsonl")).step_open
    with pytest.raises(NotBetweenSteps):
        e.cancel_job("1")


def test_abandon_frees_a_job_stuck_inside_a_step(tmp_path: Path) -> None:
    e, _ = cut_in_step_one(tmp_path)
    drives = e.drives.drives  # type: ignore[attr-defined]
    del drives["/dev/sdb"]
    with pytest.raises(DriveChanged):
        e.resume_job("1", {})
    with pytest.raises(Busy):
        e.plan_create(["/dev/sdc"])
    assert parse_resume_options({"resolution": "abandon"}) is Resolution.ABANDON
    # Not held up by the drives, or by the battery: it runs nothing.
    e._on_battery = lambda: True
    report = e.resume_job("1", {"resolution": "abandon"}).run()
    assert report.state == "failed" and "given up at step 1" in report.message
    assert e.runner.calls == []  # type: ignore[union-attr]
    e.job_finished("1", report)
    assert e.state == "idle" and e.layout is None
    e._on_battery = lambda: False
    assert e.plan_create(["/dev/sdc"]).kind.value == "create"


def test_a_cancel_request_does_not_break_on_a_pause_inside_a_step(tmp_path: Path) -> None:
    holder: dict[str, Any] = {}

    def cut(i: int, argv: tuple[str, ...]) -> bool:
        if i == 0:
            holder["e"].cancel_job("1")  # takes effect at the next step boundary
            del holder["e"].drives.drives["/dev/sdb"]  # but the check stops it first
        return False

    e = run_engine(tmp_path, runner=FakeRunner(cut=cut))
    holder["e"] = e
    plan = e.plan_create(["/dev/sda", "/dev/sdb"])
    report = e.execute(plan.id, plan.digest, opts(plan)).run()
    assert report.state == "paused" and "/dev/sdb is missing" in report.message
    final = e.job_finished("1", report)
    assert final is not None and final.state == "paused"
    assert e.state == "paused" and e.active_job == "1"


def test_resume_options() -> None:
    assert parse_resume_options({}) is None
    assert parse_resume_options({"resolution": "done"}) is Resolution.DONE
    for bad in ({"resolution": "maybe"}, {"other": 1}):
        with pytest.raises(InvalidArgument):
            parse_resume_options(bad)


def test_jobs_need_to_exist(tmp_path: Path) -> None:
    e = run_engine(tmp_path)
    for attempt in (
        lambda: e.authorize_cancel("9"),
        lambda: e.authorize_resume("9", {}),
        lambda: e.cancel_job("../1"),
    ):
        with pytest.raises(EngineError):
            attempt()


# --- layout records on the drives --------------------------------------------


class FakeRecords:
    def __init__(self, records: dict[str, str | None]) -> None:
        self.records = records  # partition -> layout JSON, or None if unreadable

    def partitions(self) -> list[str]:
        return sorted(self.records)

    def read(self, device: str) -> str:
        text = self.records[device]
        if text is None:
            raise ValueError("the layout record is damaged (checksum mismatch)")
        return text


def two_drive_layout() -> Any:
    plan = make_plan([4 * TB, 4 * TB], ["/dev/sda", "/dev/sdb"], ["wwn:0x1", "wwn:0x2"])
    return layout_from_plan(plan)


def records_engine(tmp_path: Path, records: dict[str, str | None], file: Any = None) -> Engine:
    if file is not None:
        (tmp_path / "layout.json").write_text(file.to_json())
    return Engine(str(tmp_path), FakeDrives(dict(DRIVES)), clock=Clock(), meta=FakeRecords(records))


def test_layout_is_taken_from_the_drives_when_the_state_file_is_missing(tmp_path: Path) -> None:
    layout = two_drive_layout()
    e = records_engine(tmp_path, {"/dev/sda1": layout.to_json(), "/dev/sdb1": layout.to_json()})
    assert e.layout == layout
    assert Layout.from_json((tmp_path / "layout.json").read_text()) == layout
    with pytest.raises(LayoutExists):
        e.plan_create(["/dev/sdc"])  # never offered over an existing pool


def test_one_damaged_record_does_not_hide_the_others(tmp_path: Path) -> None:
    layout = two_drive_layout()
    e = records_engine(tmp_path, {"/dev/sda1": layout.to_json(), "/dev/sdb1": None})
    assert e.layout == layout


def test_drives_that_disagree_block_planning(tmp_path: Path) -> None:
    layout = two_drive_layout()
    other = layout_from_plan(make_plan([8 * TB, 8 * TB], ["/dev/sdc", "/dev/sdd"]))
    e = records_engine(tmp_path, {"/dev/sda1": layout.to_json(), "/dev/sdc1": other.to_json()})
    with pytest.raises(LayoutUnreadable, match="disagree.*/dev/sda1.*/dev/sdc1"):
        e.plan_create(["/dev/sdb"])


def test_unreadable_records_block_planning(tmp_path: Path) -> None:
    e = records_engine(tmp_path, {"/dev/sda1": None})
    with pytest.raises(LayoutUnreadable, match="none can be read"):
        e.plan_create(["/dev/sdb"])


def test_state_file_must_match_the_drives(tmp_path: Path) -> None:
    layout = two_drive_layout()
    other = layout_from_plan(make_plan([8 * TB, 8 * TB], ["/dev/sda", "/dev/sdb"]))
    e = records_engine(tmp_path, {"/dev/sda1": other.to_json()}, file=layout)
    with pytest.raises(LayoutUnreadable, match="differs"):
        e.plan_add("/dev/sdc")
    assert e.layout is None


def test_matching_state_file_and_drives(tmp_path: Path) -> None:
    layout = two_drive_layout()
    e = records_engine(tmp_path, {"/dev/sda1": layout.to_json()}, file=layout)
    assert e.layout == layout


def test_no_tk_meta_partitions_means_a_fresh_box(tmp_path: Path) -> None:
    e = records_engine(tmp_path, {})
    assert e.layout is None
    e.plan_create(["/dev/sda"])


def test_unfinished_job_skips_the_cross_check(tmp_path: Path) -> None:
    (tmp_path / "jobs").mkdir()
    (tmp_path / "jobs" / "1.jsonl").write_text("garbage\n")
    layout = two_drive_layout()
    other = layout_from_plan(make_plan([8 * TB, 8 * TB], ["/dev/sda", "/dev/sdb"]))
    e = records_engine(tmp_path, {"/dev/sda1": other.to_json()}, file=layout)
    assert e.layout == layout  # records may be mid-update; planning is Busy anyway
    with pytest.raises(Busy):
        e.plan_add("/dev/sdc")


def test_udisks_finds_tk_meta_partitions() -> None:
    from tamarack.udisks import find_meta_partitions

    objects = udisks()
    objects["/org/freedesktop/UDisks2/block_devices/sda1"][P]["Name"] = "tk-meta"
    assert find_meta_partitions(objects) == ["/dev/sda1"]


# --- health ------------------------------------------------------------------


def test_health_without_a_pool(tmp_path: Path) -> None:
    assert engine(tmp_path).health() == {
        "status": "none",
        "degraded_layers": [],
        "failures_tolerated_now": 0,
        "drives": [],
    }


def test_health_of_a_good_pool_then_a_failing_and_a_missing_drive(tmp_path: Path) -> None:
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb", "/dev/sdc"])
    health = e.health()
    assert health["status"] == "ok"
    assert [d["state"] for d in health["drives"]] == ["ok", "ok", "ok"]
    fake = e.drives  # type: ignore[assignment]
    fake.smart["/dev/sdb"] = ("failing", "12 reallocated or pending bad sectors")  # type: ignore[attr-defined]
    del fake.drives["/dev/sdc"]  # type: ignore[attr-defined]
    health = e.health()
    assert health["status"] == "warning"
    assert health["drives"][1] == {
        "device": "/dev/sdb",
        "state": "failing",
        "detail": "12 reallocated or pending bad sectors",
    }
    assert health["drives"][2]["state"] == "missing"


def test_health_reports_degraded_layers_first(tmp_path: Path) -> None:
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb", "/dev/sdc", "/dev/sdd"])
    (Path(e.root) / "sys" / "block" / "md126" / "md" / "degraded").write_text("1\n")
    health = e.health()
    assert health["status"] == "degraded" and health["degraded_layers"] == [1]


def test_udisks_smart_health() -> None:
    from tamarack.udisks import ATA, NVME, find_health

    objects = udisks()
    drive = objects["/org/freedesktop/UDisks2/drives/WDC_1"]
    assert find_health(objects, ["/dev/sda", "/dev/sdz"]) == {
        "/dev/sda": ("unknown", "no SMART data"),
        "/dev/sdz": ("missing", "not attached"),
    }
    drive[ATA] = {"SmartSupported": True, "SmartEnabled": True, "SmartFailing": False}
    assert find_health(objects, ["/dev/sda"])["/dev/sda"] == ("ok", "")
    drive[ATA]["SmartNumBadSectors"] = 3
    assert find_health(objects, ["/dev/sda"])["/dev/sda"][0] == "failing"
    drive[ATA]["SmartFailing"] = True
    assert find_health(objects, ["/dev/sda"])["/dev/sda"] == (
        "failing",
        "SMART says the drive is failing",
    )
    del drive[ATA]
    drive[NVME] = {"SmartCriticalWarning": ["spare", "temperature"]}
    assert find_health(objects, ["/dev/sda"])["/dev/sda"] == ("failing", "spare, temperature")
    drive[NVME] = {"SmartCriticalWarning": []}
    assert find_health(objects, ["/dev/sda"])["/dev/sda"] == ("ok", "")


# --- snapshot schedule -------------------------------------------------------


def test_snapshot_schedule_defaults_and_changes(tmp_path: Path) -> None:
    from tamarack.engine import DEFAULT_SCHEDULE

    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb"])
    assert (
        e.snapshot_schedule
        == DEFAULT_SCHEDULE
        == {
            "hourly": 24,
            "daily": 7,
            "weekly": 4,
            "monthly": 6,
        }
    )
    wanted = {"hourly": 12, "daily": 14, "weekly": 0, "monthly": 3}
    assert e.authorize_snapshot_schedule(wanted) == "io.github.theronconrey.tamarack.configure"
    assert e.set_snapshot_schedule(wanted) == wanted
    assert e.snapshot_schedule == wanted
    assert e.runner.calls[-1] == (  # type: ignore[union-attr]
        "snapper",
        "--config",
        "tamarack",
        "set-config",
        "TIMELINE_CREATE=yes",
        "TIMELINE_LIMIT_HOURLY=12",
        "TIMELINE_LIMIT_DAILY=14",
        "TIMELINE_LIMIT_WEEKLY=0",
        "TIMELINE_LIMIT_MONTHLY=3",
    )
    e.set_snapshot_schedule(dict.fromkeys(wanted, 0))
    assert "TIMELINE_CREATE=no" in e.runner.calls[-1]  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "schedule",
    [
        {"hourly": 1, "daily": 1, "weekly": 1},
        {"hourly": 1, "daily": 1, "weekly": 1, "monthly": 1, "yearly": 1},
        {"hourly": -1, "daily": 1, "weekly": 1, "monthly": 1},
        {"hourly": 1001, "daily": 1, "weekly": 1, "monthly": 1},
        {"hourly": True, "daily": 1, "weekly": 1, "monthly": 1},
        {"hourly": "24", "daily": 1, "weekly": 1, "monthly": 1},
    ],
)
def test_bad_snapshot_schedules(tmp_path: Path, schedule: dict[str, Any]) -> None:
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb"])
    with pytest.raises(InvalidArgument):
        e.authorize_snapshot_schedule(schedule)


def test_snapshot_schedule_needs_a_pool_and_a_runner(tmp_path: Path) -> None:
    good = {"hourly": 1, "daily": 1, "weekly": 1, "monthly": 1}
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    with pytest.raises(NoLayout):
        run_engine(tmp_path / "a").set_snapshot_schedule(good)
    with pytest.raises(NotSupported):
        run_engine(tmp_path / "b", ["/dev/sda"], runner=None).set_snapshot_schedule(good)


def test_failed_snapper_keeps_the_old_schedule(tmp_path: Path) -> None:
    from tamarack.job import Result

    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb"])

    class Failing(FakeRunner):
        def run(self, argv: tuple[str, ...]) -> Result:
            return Result(1, "snapper: config 'tamarack' not found\n")

    e.runner = Failing()
    with pytest.raises(EngineError, match="not found"):
        e.set_snapshot_schedule({"hourly": 1, "daily": 1, "weekly": 1, "monthly": 1})
    assert e.snapshot_schedule["hourly"] == 24


def test_space_is_empty_until_the_volume_is_mounted(tmp_path: Path) -> None:
    assert run_engine(tmp_path, ["/dev/sda", "/dev/sdb"]).space() == {}


def test_space_reports_the_mounted_volume_like_df(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb"])
    mount = os.path.join(e.root, "srv/tamarack")
    monkeypatch.setattr(os.path, "ismount", lambda p: p == mount)
    fake = os.statvfs_result((4096, 4096, 1000, 400, 350, 0, 0, 0, 0, 255))
    monkeypatch.setattr(os, "statvfs", lambda p: fake)
    # size = blocks; used = blocks - bfree; free = bavail (what users can write)
    assert e.space() == {"size": 4096000, "used": 2457600, "free": 1433600}


# --- drives tab, upgrade advisor, history -------------------------------------


def test_drive_details_in_layout_order_without_missing_drives(tmp_path: Path) -> None:
    e = engine(tmp_path, ["/dev/sdc", "/dev/sda"])
    assert [d["device"] for d in e.drive_details()] == ["/dev/sdc", "/dev/sda"]
    assert e.drive_details()[0]["size"] == 8 * TB
    del e.drives.drives["/dev/sdc"]  # type: ignore[attr-defined]
    assert [d["device"] for d in e.drive_details()] == ["/dev/sda"]
    assert engine(tmp_path / "x").drive_details() == []


def test_find_details_reads_ata_and_nvme_smart() -> None:
    objects = {
        "/d/a": {
            "org.freedesktop.UDisks2.Drive": {
                "Vendor": "",
                "Model": "WDC WD40EFRX",
                "Serial": "WD-1",
                "Size": 4 * TB,
                "RotationRate": 5400,
            },
            "org.freedesktop.UDisks2.Drive.Ata": {
                "SmartSupported": True,
                "SmartEnabled": True,
                "SmartTemperature": 309.15,
                "SmartPowerOnSeconds": 7200 * 3600,
            },
        },
        "/b/a": {"org.freedesktop.UDisks2.Block": {"Device": b"/dev/sda\0", "Drive": "/d/a"}},
        "/d/n": {
            "org.freedesktop.UDisks2.Drive": {"Model": "Fast", "Size": 2 * TB, "RotationRate": 0},
            "org.freedesktop.UDisks2.NVMe.Controller": {
                "SmartTemperature": 0,
                "SmartPowerOnHours": 12,
            },
        },
        "/b/n": {"org.freedesktop.UDisks2.Block": {"Device": b"/dev/nvme0n1\0", "Drive": "/d/n"}},
    }
    found = find_details(objects, ["/dev/sda", "/dev/nvme0n1", "/dev/gone"])
    assert found["/dev/sda"] == {
        "model": "WDC WD40EFRX",
        "serial": "WD-1",
        "size": 4 * TB,
        "kind": "hdd",
        "temperature_c": 36,
        "power_on_hours": 7200,
    }
    assert found["/dev/nvme0n1"]["kind"] == "ssd"
    assert found["/dev/nvme0n1"]["temperature_c"] is None  # 0 K: not reported
    assert found["/dev/nvme0n1"]["power_on_hours"] == 12
    assert "/dev/gone" not in found


def test_upgrades_offer_matching_the_largest_drive(tmp_path: Path) -> None:
    e = engine(tmp_path, ["/dev/sda", "/dev/sdb", "/dev/sdc"])  # 4, 4, 8 TB
    up = e.upgrades()
    assert up["usable"] == e.usable_bytes
    assert [r["device"] for r in up["replace"]] == ["/dev/sda", "/dev/sdb"]
    assert all(r["size"] == 8 * TB and r["usable_after"] > up["usable"] for r in up["replace"])
    assert up["add"]["size"] == 8 * TB and up["add"]["usable_after"] > up["usable"]


def test_upgrades_match_the_real_replace_plan(tmp_path: Path) -> None:
    e = engine(tmp_path, ["/dev/sda", "/dev/sdb", "/dev/sdc"])
    best = e.upgrades()["replace"][0]
    real = e.plan_replace(best["device"], "/dev/sdd")  # an 8 TB drive
    assert json.loads(real.summary_json)["after"]["usable_bytes_nominal"] == best["usable_after"]


def test_upgrades_when_all_drives_match_only_offer_adding(tmp_path: Path) -> None:
    e = engine(tmp_path, ["/dev/sda", "/dev/sdb"])  # 4, 4 TB
    assert e.upgrades()["replace"] == []
    assert e.upgrades()["add"]["size"] == 4 * TB
    (tmp_path / "4").mkdir()
    four = engine(tmp_path / "4", ["/dev/sda", "/dev/sdb", "/dev/sdc", "/dev/sdd"])
    assert four.upgrades()["add"] is None  # a fifth drive isn't supported yet
    assert engine(tmp_path / "none").upgrades() == {}


def test_job_history_newest_first(tmp_path: Path) -> None:
    e = run_engine(tmp_path)
    assert e.job_history() == []
    plan = e.plan_create(["/dev/sda", "/dev/sdb"])
    run = e.execute(plan.id, plan.digest, opts(plan))
    e.job_finished("1", run.run())
    plan = e.plan_add("/dev/sdc")
    jobs = tmp_path / "state" / "jobs"
    start(plan.document, "2", str(jobs / "2.jsonl"), FakeRunner(), gate=lambda n: "stop")
    (jobs / "3.jsonl").write_text("garbage\n")
    history = e.job_history()
    assert [h["id"] for h in history] == ["3", "2", "1"]
    assert history[0]["result"] == "unreadable"
    assert history[1]["kind"] == "add" and history[1]["result"] == "paused"
    assert history[1]["ended"] == "" and history[1]["erases"] == ["/dev/sdc"]
    assert history[1]["usable_after"] > history[1]["usable_before"] > 0
    first = history[2]
    assert first["kind"] == "create" and first["result"] == "completed"
    assert first["ended"].endswith("Z") and first["usable_before"] == 0
    assert first["step"] == first["steps"] > 0


def test_job_status_says_whether_a_person_must_check_or_can_cancel(tmp_path: Path) -> None:
    e = engine(tmp_path, ["/dev/sda", "/dev/sdb"])
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    plan = e.plan_add("/dev/sdc")
    start(plan.document, "1", str(jobs / "1.jsonl"), FakeRunner(), gate=lambda n: "stop")
    between = e.job_status("1")
    assert between.state == "paused" and between.can_cancel and not between.needs_check

    # Power lost during "mdadm --add": no rule can tell whether it took effect.
    def cut(_: int, argv: tuple[str, ...]) -> bool:
        return argv[0] == "mdadm" and "--add" in argv

    with pytest.raises(PowerCut):
        start(plan.document, "2", str(jobs / "2.jsonl"), FakeRunner(cut=cut))
    stuck = e.job_status("2")
    assert stuck.state == "paused" and stuck.needs_check and not stuck.can_cancel


def test_find_drive_tells_nvme_namespaces_apart() -> None:
    controller = {
        "org.freedesktop.UDisks2.Drive": {"WWN": "", "Serial": "S6P", "Size": 2 * TB},
    }
    objects: dict[str, Any] = {"/d/n": controller}
    for nsid in (1, 2):
        objects[f"/b/n{nsid}"] = {
            "org.freedesktop.UDisks2.Block": {
                "Device": f"/dev/nvme0n{nsid}\0".encode(),
                "Drive": "/d/n",
                "Size": TB,
            },
            "org.freedesktop.UDisks2.NVMe.Namespace": {"NSID": nsid, "NGUID": "", "EUI64": ""},
        }
    one = find_drive(objects, "/dev/nvme0n1", unused=False).identity
    two = find_drive(objects, "/dev/nvme0n2", unused=False).identity
    assert (one, two) == ("serial:S6P:n1", "serial:S6P:n2")


def test_rotation_rate_minus_one_is_a_hard_drive() -> None:
    def drive(**extra: Any) -> dict[str, Any]:
        return {
            "/d/a": {"org.freedesktop.UDisks2.Drive": {"Model": "M", "Size": TB, **extra}},
            "/b/a": {"org.freedesktop.UDisks2.Block": {"Device": b"/dev/sda\0", "Drive": "/d/a"}},
        }

    kinds = [
        find_details(drive(**rate), ["/dev/sda"])["/dev/sda"]["kind"]
        for rate in ({"RotationRate": -1}, {"RotationRate": 7200}, {"RotationRate": 0}, {})
    ]
    assert kinds == ["hdd", "hdd", "ssd", ""]


def test_planning_refuses_drives_that_may_not_join_and_warns_about_the_rest(
    tmp_path: Path,
) -> None:
    e = engine(tmp_path, ["/dev/sda", "/dev/sdb"])
    fake: FakeDrives = e.drives  # type: ignore[assignment]
    fake.verdicts["/dev/sdc"] = {
        "device": "/dev/sdc",
        "verdict": "refuse",
        "reasons": ["it is connected by USB"],
        "warnings": [],
    }
    with pytest.raises(InvalidArgument, match="can't join the pool: it is connected by USB"):
        e.plan_add("/dev/sdc")
    fake.verdicts["/dev/sdd"] = {
        "device": "/dev/sdd",
        "verdict": "warn",
        "reasons": [],
        "warnings": ["/dev/sdd holds a 8 TB NTFS drive; joining the pool erases it"],
    }
    plan = e.plan_add("/dev/sdd")
    assert plan.warnings[0].startswith("/dev/sdd holds a 8 TB NTFS drive")
    assert plan.document["warnings"][0] == plan.warnings[0]  # part of what is reviewed
    verdicts = {c["device"]: c["verdict"] for c in e.candidates()}
    assert verdicts["/dev/sda"] == "pool" and verdicts["/dev/sdc"] == "refuse"


SNAPPER_INFO = """<?xml version="1.0"?>
<snapshot>
  <type>single</type>
  <num>{num}</num>
  <date>{date}</date>
  <description>{description}</description>
  <cleanup>timeline</cleanup>
</snapshot>
"""


def test_snapshots_read_from_snapper_info_files(tmp_path: Path) -> None:
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb"])
    snaps = Path(e.root) / "srv/tamarack/shares/.snapshots"
    for num, date in (
        (1, "2026-11-23 01:00:01"),
        (2, "2026-11-23 02:00:01"),
        (10, "2026-11-24 03:00:02"),
    ):
        (snaps / str(num)).mkdir(parents=True)
        (snaps / str(num) / "info.xml").write_text(
            SNAPPER_INFO.format(num=num, date=date, description="timeline")
        )
    (snaps / "3").mkdir()
    (snaps / "3" / "info.xml").write_text("<not snapper")  # skipped, not fatal
    (snaps / "4").mkdir()
    (snaps / "4" / "info.xml").write_text(SNAPPER_INFO.format(num=5, date="x", description=""))
    found = e.snapshots()
    assert [s["number"] for s in found] == [10, 2, 1]  # newest first
    assert found[0] == {
        "number": 10,
        "date": "2026-11-24T03:00:02Z",
        "kind": "single",
        "cleanup": "timeline",
        "description": "timeline",
    }
    (tmp_path / "none").mkdir()
    assert run_engine(tmp_path / "none").snapshots() == []  # no pool


def test_browse_and_restore_through_the_engine(tmp_path: Path) -> None:
    e = run_engine(tmp_path, ["/dev/sda", "/dev/sdb"])
    shares = Path(e.root) / "srv/tamarack/shares"
    snap = shares / ".snapshots" / "7"
    (snap / "snapshot" / "docs").mkdir(parents=True)
    (snap / "snapshot" / "docs" / "plan.txt").write_text("v1")
    (snap / "info.xml").write_text(
        SNAPPER_INFO.format(num=7, date="2026-11-20 14:00:00", description="timeline")
    )
    (shares / "docs").mkdir()
    assert e.authorize_restore(7, "docs/plan.txt") == "io.github.theronconrey.tamarack.restore"
    for number, path in ((8, "docs"), (0, "docs"), (7, "../etc")):
        with pytest.raises(InvalidArgument):
            e.authorize_restore(number, path)
    listing = e.browse_snapshot(7, "docs")
    assert [x["name"] for x in listing["entries"]] == ["plan.txt"]
    new = e.restore_from_snapshot(7, "docs/plan.txt")
    assert new.startswith("docs/plan (from 2026-11-2") and new.endswith(").txt")
    assert (shares / new).read_text() == "v1"
    with pytest.raises(InvalidArgument, match="not in this snapshot"):
        e.restore_from_snapshot(7, "docs/missing.txt")
