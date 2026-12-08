# SPDX-License-Identifier: GPL-3.0-or-later
"""Pools of 5 or more drives: a UPS is required, and health counts RAID6's spare tolerance."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_engine import Clock, FakeDrives, FakeRunner, healthy_sysfs, md_members

from tamarack.engine import Engine, NoUps, UpsRequired
from tamarack.layout import layout_from_plan
from tamarack.planner import make_plan
from tamarack.runner import ups_external

TB = 10**12
SIX = {f"/dev/sd{c}": (4 * TB, f"wwn:0x{i + 1}") for i, c in enumerate("abcdef")}


def pool(tmp_path: Path, devices: list[str], **kw: Any) -> Engine:
    state, root = tmp_path / "state", tmp_path / "root"
    state.mkdir()
    root.mkdir()
    plan = make_plan([SIX[d][0] for d in devices], devices, [SIX[d][1] for d in devices])
    layout = layout_from_plan(plan)
    (state / "layout.json").write_text(layout.to_json())
    kw.setdefault("runner", FakeRunner())
    e = Engine(str(state), FakeDrives(dict(SIX)), clock=Clock(), root=str(root), **kw)
    healthy_sysfs(root, len(layout.layers))
    e.confirm_backup()
    return e


def missing(e: Engine, layer: int, count: int) -> None:
    md = f"md{127 - layer}"
    (Path(e.root) / "sys" / "block" / md / "md" / "degraded").write_text(f"{count}\n")


FOUR = ["/dev/sda", "/dev/sdb", "/dev/sdc", "/dev/sdd"]
FIVE = [*FOUR, "/dev/sde"]


def test_going_to_five_drives_needs_a_ups_and_no_ups_does_not_skip_it(tmp_path: Path) -> None:
    e = pool(tmp_path, FOUR)
    plan = e.plan_add("/dev/sde")
    options = {"confirm-erase": ["/dev/sde"], "no-ups": True}
    with pytest.raises(UpsRequired, match="5 or more drives"):
        e.execute(plan.id, plan.digest, options)
    assert e.runner.calls == []  # type: ignore[union-attr]


def test_with_a_ups_going_to_five_drives_runs(tmp_path: Path) -> None:
    e = pool(tmp_path, FOUR, ups_present=lambda: True)
    plan = e.plan_add("/dev/sde")
    run = e.execute(plan.id, plan.digest, {"confirm-erase": ["/dev/sde"]})
    report = run.run()
    assert report.state == "completed", report.message
    e.job_finished(run.job_id, report)
    assert e.layout is not None and e.layout.drive_failures_tolerated == 2


def test_changes_to_a_five_drive_pool_need_a_ups_too(tmp_path: Path) -> None:
    e = pool(tmp_path, FIVE)
    plan = e.plan_add("/dev/sdf")
    with pytest.raises(UpsRequired):
        e.execute(plan.id, plan.digest, {"confirm-erase": ["/dev/sdf"], "no-ups": True})
    plan = e.plan_replace("/dev/sda", "/dev/sdf")
    with pytest.raises(UpsRequired):
        e.execute(plan.id, plan.digest, {"confirm-erase": ["/dev/sdf"], "no-ups": True})


def test_a_rebuild_keeps_the_choice_to_go_ahead_without_a_ups(tmp_path: Path) -> None:
    e = pool(tmp_path, FIVE)
    del e.drives.drives["/dev/sdc"]  # type: ignore[attr-defined]
    md_members(e, missing=["/dev/sdc"])  # a rebuild is refused unless md lacks the drive
    plan = e.plan_rebuild("/dev/sdc", "/dev/sdf")
    with pytest.raises(NoUps):
        e.execute(plan.id, plan.digest, {"confirm-erase": ["/dev/sdf"]})
    e.execute(plan.id, plan.digest, {"confirm-erase": ["/dev/sdf"], "no-ups": True})


def test_four_drive_pools_keep_the_choice_too(tmp_path: Path) -> None:
    e = pool(tmp_path, ["/dev/sda", "/dev/sdb", "/dev/sdc"])
    plan = e.plan_add("/dev/sdd")
    with pytest.raises(NoUps):
        e.execute(plan.id, plan.digest, {"confirm-erase": ["/dev/sdd"]})
    e.execute(plan.id, plan.digest, {"confirm-erase": ["/dev/sdd"], "no-ups": True})


def test_an_external_ups_is_the_admins_word_in_engine_conf(tmp_path: Path) -> None:
    conf = tmp_path / "engine.conf"
    assert not ups_external(str(conf))
    conf.write_text("[execution]\nenabled = yes\n")
    assert not ups_external(str(conf))
    conf.write_text("[execution]\nenabled = yes\n[power]\nups = External\n")
    assert ups_external(str(conf))
    conf.write_text("[power]\nups = yes\n")
    assert not ups_external(str(conf))
    conf.write_text("not an ini file")
    assert not ups_external(str(conf))


def test_a_raid6_pool_missing_one_drive_still_survives_one_more(tmp_path: Path) -> None:
    e = pool(tmp_path, FIVE)
    assert e.health()["failures_tolerated_now"] == 2
    missing(e, 1, 1)
    health = e.health()
    assert health["status"] == "degraded" and health["failures_tolerated_now"] == 1
    missing(e, 1, 2)
    assert e.health()["failures_tolerated_now"] == 0


def test_a_raid5_pool_missing_one_drive_survives_no_more(tmp_path: Path) -> None:
    e = pool(tmp_path, FOUR)
    assert e.health()["failures_tolerated_now"] == 1
    missing(e, 1, 1)
    assert e.health()["failures_tolerated_now"] == 0


def test_a_layer_not_assembled_survives_nothing(tmp_path: Path) -> None:
    e = pool(tmp_path, FIVE)
    (Path(e.root) / "dev" / "md" / "tk-l1").unlink()
    assert e.health()["failures_tolerated_now"] == 0
