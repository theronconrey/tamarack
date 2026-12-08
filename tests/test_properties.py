# SPDX-License-Identifier: GPL-3.0-or-later
"""Rules checked over many generated inputs, not chosen cases.

The other tests pin examples. These state a rule (a drive is never given
more than it has; what the dry run shows is what would run) and check it
over a few thousand generated cases, with the standard library's seeded
``random.Random``: no new dependency, and every run is the same, so a
failure names the seed that reproduces it.
"""

from __future__ import annotations

import json
import os
import random
import shlex
from collections import Counter

import pytest

from tamarack.commands import META_PARTLABEL, build_steps, partitions
from tamarack.engine import InvalidArgument, validate_device_path
from tamarack.grow import plan_add_drive
from tamarack.layout import Layout, layout_from_plan
from tamarack.model import Level, Plan
from tamarack.ops import ALLOWED_PROGRAMS, cmd
from tamarack.planner import END_RESERVE, META_PARTITION, START_RESERVE, make_plan
from tamarack.replace import plan_replace
from tamarack.restore import NAME_MAX, RestoreError, restored_name, split_path
from tamarack.review import digest, document
from tamarack.steps import ChangePlan, UnsupportedChange
from tamarack.system import _unescape
from tamarack.units import GiB, MiB, align_down, parse_size

TB = 10**12
SEEDS = range(1, 401)
# Sizes drives are sold in, and a few awkward ones: just over the minimum,
# near-equal pairs (inside and outside the bucketing tolerance), odd bytes.
COMMON = [2 * GiB, 120 * 10**9, 500 * 10**9, 1 * TB, 2 * TB, 4 * TB, 8 * TB, 16 * TB, 20 * TB]


def drive_size(rng: random.Random) -> int:
    base = rng.choice(COMMON)
    kind = rng.randrange(4)
    if kind == 0:
        return base
    if kind == 1:
        return base + rng.randrange(0, 64 * MiB)  # the same model, a few MB apart
    if kind == 2:
        return base + rng.randrange(0, base // 50)  # up to 2% apart: may or may not bucket
    return rng.randrange(2 * GiB, 20 * TB)


def devices(count: int) -> list[str]:
    return [f"/dev/sd{chr(ord('a') + i)}" for i in range(count)]


def fresh_plan(rng: random.Random, count: int | None = None) -> Plan:
    count = count or rng.randrange(1, 5)
    sizes = [drive_size(rng) for _ in range(count)]
    return make_plan(sizes, devices(count), [f"serial:D{i}" for i in range(count)])


def check_layout(layout: Layout, where: str) -> None:
    """What must hold for any layout the planners hand out."""
    layout.validate()
    for index, disk in enumerate(layout.drives):
        assert layout.free(index) >= 0, f"{where}: {disk.device} is over-allocated"
    for layer in layout.layers:
        assert layer.slice_size > 0, where
        assert layer.slice_size % MiB == 0, f"{where}: layer {layer.index} is not MiB-aligned"
        assert layer.level is not Level.UNUSED, where
    assert layout.usable_nominal <= sum(d.size for d in layout.drives), where
    # The stored form reads back as the same layout.
    assert Layout.from_json(layout.to_json()) == layout, where


@pytest.mark.parametrize("seed", SEEDS)
def test_a_fresh_plan_never_gives_a_drive_more_than_it_has(seed: int) -> None:
    plan = fresh_plan(random.Random(seed))
    where = f"seed {seed}"
    assert plan.unallocated >= 0, where
    assert plan.usable_nominal <= plan.raw_total, where
    for layer in plan.layers:
        assert layer.slice_size > 0 and layer.slice_size % MiB == 0, where
        assert len(set(layer.members)) == len(layer.members), where
    if len(plan.drives) >= 2:
        # Every layer that holds data survives the loss of one drive.
        assert all(layer.drive_failures_tolerated >= 1 for layer in plan.used_layers), where
        assert all(len(layer.members) >= 2 for layer in plan.used_layers), where

    # The partitions that would be made fit on each drive, numbered 1..n.
    parts = partitions(plan)
    for index, drive in enumerate(plan.drives):
        mine = sorted((p for p in parts if p.drive == index), key=lambda p: p.number)
        assert [p.number for p in mine] == list(range(1, len(mine) + 1)), where
        assert mine[0].label == META_PARTLABEL and mine[0].size == META_PARTITION, where
        assert all(p.size % MiB == 0 for p in mine), where
        end = START_RESERVE + sum(p.size for p in mine)
        assert end + END_RESERVE <= drive.size, f"{where}: partitions run off {drive.device}"

    check_layout(layout_from_plan(plan), where)


@pytest.mark.parametrize("seed", SEEDS)
def test_the_order_drives_are_listed_in_does_not_change_the_plan(seed: int) -> None:
    rng = random.Random(seed)
    count = rng.randrange(2, 5)
    sizes = [drive_size(rng) for _ in range(count)]
    shuffled = sizes[:]
    rng.shuffle(shuffled)
    a, b = make_plan(sizes), make_plan(shuffled)

    def shape(plan: Plan) -> Counter[tuple[str, int, int]]:
        return Counter(
            (layer.level.value, layer.slice_size, len(layer.members)) for layer in plan.layers
        )

    assert shape(a) == shape(b), f"seed {seed}"
    assert a.usable_nominal == b.usable_nominal, f"seed {seed}"


@pytest.mark.parametrize("seed", SEEDS)
def test_what_the_dry_run_shows_is_what_would_run(seed: int) -> None:
    """A plan's steps only call allowed programs, and each command's display
    line, read back by a shell's rules, is exactly its argument list."""
    plan = fresh_plan(random.Random(seed))
    for step in build_steps(plan):
        for command in step.commands:
            assert command.program in ALLOWED_PROGRAMS
            assert shlex.split(command.shell()) == list(command.argv), f"seed {seed}"
    # The digest the owner approves is a function of the plan alone.
    assert digest(document(plan)) == digest(document(plan)), f"seed {seed}"


ARGUMENT_PIECES = [
    "a",
    "b c",
    "'",
    '"',
    "$HOME",
    ";",
    "|",
    "&",
    "`id`",
    "$(id)",
    "\\",
    "*",
    "é",
    "\t",
    "#",
    "-x",
    "=",
]


@pytest.mark.parametrize("seed", SEEDS)
def test_any_argument_is_shown_quoted_as_itself(seed: int) -> None:
    rng = random.Random(seed)
    args = [
        "".join(rng.choice(ARGUMENT_PIECES) for _ in range(rng.randrange(1, 5)))
        for _ in range(rng.randrange(1, 6))
    ]
    tolerate = rng.random() < 0.3
    command = cmd("mdadm", *args, tolerate_failure=tolerate)
    shown = shlex.split(command.shell())
    if tolerate:
        assert shown[-2:] == ["||", ":"], f"seed {seed}"
        shown = shown[:-2]
    assert shown == ["mdadm", *args], f"seed {seed}"


def grown(rng: random.Random) -> tuple[Layout, list[ChangePlan]]:
    """A pool grown one drive at a time from a fresh one- or two-drive pool."""
    layout = layout_from_plan(fresh_plan(rng, rng.randrange(1, 3)))
    changes = []
    while len(layout.drives) < 4:
        n = len(layout.drives)
        try:
            change = plan_add_drive(layout, drive_size(rng), devices(n + 1)[n], f"serial:D{n}")
        except UnsupportedChange:
            break
        except ValueError:
            continue  # this drive can't join (too small for the pool); try another
        changes.append(change)
        layout = change.after
    return layout, changes


def check_change(change: ChangePlan, where: str) -> None:
    before, after = change.before, change.after
    check_layout(after, where)
    assert change.usable_after >= change.usable_before, f"{where}: the pool got smaller"
    for step in change.steps:
        for command in step.commands:
            assert shlex.split(command.shell().removesuffix(" || :")) == list(command.argv), where
    # Space that held data keeps holding it: no layer disappears or shrinks.
    after_layers = {layer.index: layer for layer in after.layers}
    for layer in before.layers:
        assert layer.index in after_layers, f"{where}: layer {layer.index} is gone"
        assert after_layers[layer.index].slice_size == layer.slice_size, where


@pytest.mark.parametrize("seed", SEEDS)
def test_adding_a_drive_never_shrinks_the_pool_or_moves_a_drive(seed: int) -> None:
    layout, changes = grown(random.Random(seed))
    for number, change in enumerate(changes, start=1):
        where = f"seed {seed}, add {number}"
        check_change(change, where)
        # The drives already in the pool stay what and where they were.
        assert change.after.drives[: len(change.before.drives)] == change.before.drives, where
        assert len(change.after.drives) == len(change.before.drives) + 1, where
        if len(change.after.drives) >= 2:
            assert change.after.drive_failures_tolerated >= 1, where


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("failed", [False, True])
def test_replacing_a_drive_keeps_every_layer_and_its_protection(seed: int, failed: bool) -> None:
    rng = random.Random(seed)
    layout, _ = grown(rng)
    if len(layout.drives) < 2:
        return
    old = rng.randrange(len(layout.drives))
    new_size = layout.drives[old].size + rng.choice([0, 0, 1 * GiB, 2 * TB])
    try:
        change = plan_replace(
            layout, layout.drives[old].device, new_size, "/dev/sdz", failed, "serial:NEW"
        )
    except ValueError:
        return  # refused (the new drive is too small, or the change isn't supported yet)
    where = f"seed {seed}, replace drive {old}"
    check_change(change, where)
    assert len(change.after.drives) == len(layout.drives), where
    assert change.after.drive_failures_tolerated >= layout.drive_failures_tolerated, where
    others = [d for i, d in enumerate(layout.drives) if i != old]
    assert [d for i, d in enumerate(change.after.drives) if i != old] == others, where


PATH_PARTS = [
    "a",
    "b.txt",
    "dir",
    "..",
    ".",
    "",
    ".snapshots",
    ".snapshots2",
    "x y",
    "é",
    "\0",
    "/",
]


@pytest.mark.parametrize("seed", range(1, 2001))
def test_an_accepted_restore_path_stays_inside_the_shares(seed: int) -> None:
    rng = random.Random(seed)
    path = "/".join(rng.choice(PATH_PARTS) for _ in range(rng.randrange(0, 5)))
    try:
        parts = split_path(path)
    except RestoreError:
        return
    assert not path.startswith("/")
    assert all(p and p not in (".", "..") and "/" not in p and "\0" not in p for p in parts)
    assert parts[:1] != [".snapshots"]
    # Joined under a root, it is still under that root.
    joined = os.path.normpath(os.path.join("/root", *parts))
    assert joined == "/root" or joined.startswith("/root/")


NAME_PIECES = ["a", "photo", ".", "é", "日本", " ", "x" * 40, ".tar.gz", ".jpg", "." + "e" * 250]


@pytest.mark.parametrize("seed", range(1, 1001))
def test_a_restored_name_always_fits_and_says_where_it_came_from(seed: int) -> None:
    rng = random.Random(seed)
    name = "".join(rng.choice(NAME_PIECES) for _ in range(rng.randrange(1, 9)))
    name = name.encode()[:NAME_MAX].decode(errors="ignore") or "a"
    attempt = rng.choice([1, 2, 100])
    is_folder = rng.random() < 0.3
    out = restored_name(name, "2026-11-20 14.00", attempt, is_folder)
    assert len(out.encode()) <= NAME_MAX, f"seed {seed}: {len(out.encode())} bytes for {name!r}"
    assert "(from 2026-11-20 14.00" in out, f"seed {seed}"
    assert "/" not in out and out not in (".", ".."), f"seed {seed}"
    assert out != name, f"seed {seed}: the restore would have the original's name"


GOOD_DEVICE_PARTS = [
    "sda",
    "disk",
    "by-id",
    "ata-WDC_1",
    "nvme0n1",
    "mapper",
    "tk-d1-p2",
    "md",
    "a.b",
    "x:y",
    "a+b",
    "u@v",
]
BAD_DEVICE_PARTS = ["..", ".", "", " ", "a b", "$x", "é", "\n", "a;b", "a'b"]


@pytest.mark.parametrize("seed", range(1, 2001))
def test_an_accepted_device_path_is_a_plain_path_under_dev(seed: int) -> None:
    rng = random.Random(seed)
    parts = [
        rng.choice(BAD_DEVICE_PARTS if rng.random() < 0.1 else GOOD_DEVICE_PARTS)
        for _ in range(rng.randrange(1, 4))
    ]
    path = rng.choice(["/dev/", "/dev/", "/dev/", "dev/", "/", "/devx/", "/dev//"]) + "/".join(
        parts
    )
    try:
        validate_device_path(path)
    except InvalidArgument:
        return
    assert path.startswith("/dev/") and len(path) > len("/dev/")
    assert os.path.normpath(path) == path
    assert not any(c.isspace() for c in path)
    assert all(part not in ("", ".", "..") for part in path.split("/")[1:])


@pytest.mark.parametrize("seed", SEEDS)
def test_sizes_and_alignment(seed: int) -> None:
    rng = random.Random(seed)
    n = rng.randrange(1, 40 * TB)
    assert parse_size(str(n)) == n
    aligned = align_down(n)
    assert aligned % MiB == 0 and 0 <= n - aligned < MiB
    assert align_down(aligned) == aligned


def _mountinfo_escape(text: str) -> str:
    """As the kernel writes a mount point into /proc/self/mountinfo."""
    return "".join(f"\\{ord(c):03o}" if c in " \t\n\\" else c for c in text)


@pytest.mark.parametrize("seed", SEEDS)
def test_mountinfo_fields_unescape_to_the_path_they_came_from(seed: int) -> None:
    rng = random.Random(seed)
    pieces = ["/", "srv", "my data", "a\tb", "back\\slash", "new\nline", "é", "040", "\\040"]
    path = "".join(rng.choice(pieces) for _ in range(rng.randrange(1, 6)))
    assert _unescape(_mountinfo_escape(path)) == path


def test_the_layout_file_is_plain_json() -> None:
    layout = layout_from_plan(make_plan([4 * TB, 4 * TB, 8 * TB], devices(3)))
    assert Layout.from_dict(json.loads(layout.to_json())) == layout
