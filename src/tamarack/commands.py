# SPDX-License-Identifier: GPL-3.0-or-later
"""Turn a Plan into the steps that would build it.

Steps hold structured commands (see ``ops``); ``render`` shows them as a dry
run. This module only produces data and text. Nothing here runs a command:
the engine does that, from a reviewed plan, through ``tamarack.job`` and
``tamarack.runner``.
"""

from __future__ import annotations

from dataclasses import dataclass

from .model import Layer, Level, Plan
from .ops import Command, Step, cmd, render_steps
from .planner import META_PARTITION, START_RESERVE
from .units import MiB

VG_NAME = "tamarack"
LV_NAME = "data"
MOUNT_POINT = "/srv/tamarack"
# The volume's SELinux label (selinux/tamarack.te): rootcontext labels the
# root of the new, unlabelled filesystem, and all below inherits it.
DATA_CONTEXT = "system_u:object_r:tamarack_data_t:s0"
MOUNT_OPTIONS = f"compress=zstd:1,noatime,rootcontext={DATA_CONTEXT}"
MOUNT_UNIT = "srv-tamarack.mount"  # data/systemd/srv-tamarack.mount
SCRUB_TIMER = "tamarack-scrub.timer"  # data/systemd/tamarack-scrub.timer
SNAPPER_CONFIG = "tamarack"  # data/snapper/tamarack is its template
SHARES = f"{MOUNT_POINT}/shares"
# Room md keeps before the data on every member. mdadm picks 128 MiB on
# large drives but much less on small ones, and each reshape (a mirror
# becoming parity, a parity layer widening) uses some of it, after which
# there was no room left for RAID5's partial parity log. Fixed here, so
# every layer can be reshaped and still get its PPL.
MD_DATA_OFFSET = "--data-offset=128M"
# Store "any" as the array's home host. Without it mdadm records the hostname
# at create time, and early in boot (hostname still "localhost") udev treats
# the array as foreign: it comes back as tk-lN_0, started read-auto. "any"
# also lets the drives move to another box under the same names.
MD_HOMEHOST = "--homehost=any"
SNAPPER_TIMERS = ("snapper-timeline.timer", "snapper-cleanup.timer")
FS_LABEL = "tamarack"
META_PARTLABEL = "tk-meta"


@dataclass(frozen=True)
class Partition:
    drive: int  # index into plan.drives
    number: int  # GPT partition number
    size: int  # bytes
    label: str  # GPT partition label
    layer: int  # layer index, 0 for the metadata partition


def partition_path(device: str, number: int) -> str:
    """Path of partition ``number`` on ``device``.

    by-id / by-path links use ``-partN``; devices ending in a digit
    (nvme0n1, mmcblk0) use ``pN``; everything else (sda) appends N.
    """
    if device.startswith("/dev/disk/"):
        return f"{device}-part{number}"
    if device[-1].isdigit():
        return f"{device}p{number}"
    return f"{device}{number}"


def partitions(plan: Plan) -> list[Partition]:
    parts: list[Partition] = []
    next_number = {i: 2 for i in range(len(plan.drives))}
    for i in range(len(plan.drives)):
        parts.append(Partition(i, 1, 16 * MiB, META_PARTLABEL, 0))
    for layer in plan.used_layers:
        copies = 2 if layer.copies_on_same_drive else 1
        for drive in layer.members:
            for copy in range(copies):
                suffix = "ab"[copy] if copies == 2 else ""
                parts.append(
                    Partition(
                        drive,
                        next_number[drive],
                        layer.slice_size,
                        f"tk-l{layer.index}{suffix}",
                        layer.index,
                    )
                )
                next_number[drive] += 1
    return parts


def integrity_device_name(drive: int, number: int) -> str:
    """dm-integrity mapping name for partition ``number`` on drive index ``drive``."""
    return f"tk-d{drive + 1}-p{number}"


def integrity_name(part: Partition) -> str:
    return integrity_device_name(part.drive, part.number)


def md_device(layer_index: int) -> str:
    return f"/dev/md/tk-l{layer_index}"


def md_path(layer: Layer) -> str:
    return md_device(layer.index)


# Partitioning uses parted, which Fedora's SELinux policy runs confined in
# fsadm_t; the engine itself never gets raw access to disks.
FIRST_LAYER_START = START_RESERVE + META_PARTITION  # bytes from the start of a drive


def write_safety(level: Level) -> tuple[str, ...]:
    """mdadm --create options that keep a new array safe across a crash.

    RAID5 gets md's partial parity log. ``--force`` makes mdadm build it
    with every member active and resync, instead of its default of building
    onto the last member as a spare: that recovery reports the new array as
    degraded until it ends, which would block every other job (mdadm(8)).
    """
    if level is Level.RAID5:
        return ("--force", "--consistency-policy=ppl")
    return ("--bitmap=internal",)


def new_partition_table(device: str) -> Command:
    """A fresh, empty GPT, replacing whatever the drive held."""
    return cmd("parted", "--script", device, "mklabel", "gpt")


def make_partition(device: str, number: int, label: str, start: int, size: int) -> Command:
    """Partition ``number`` from ``start`` for ``size`` bytes (both MiB-aligned)."""
    actions = ["mkpart", label, f"{start // MiB}MiB", f"{(start + size) // MiB}MiB"]
    if label != META_PARTLABEL:
        actions += ["set", str(number), "raid", "on"]
    return cmd("parted", "--script", device, *actions)


def build_steps(plan: Plan) -> list[Step]:
    """The steps, as structured commands, that would build the plan."""
    parts = partitions(plan)
    partition: list[Command] = []
    for i, drive in enumerate(plan.drives):
        dev = drive.device
        partition.append(new_partition_table(dev))
        start = START_RESERVE
        for part in sorted((p for p in parts if p.drive == i), key=lambda p: p.number):
            partition.append(make_partition(dev, part.number, part.label, start, part.size))
            start += part.size
        partition.append(cmd("partprobe", dev))

    integrity: list[Command] = []
    for part in (p for p in parts if p.layer):
        path = partition_path(plan.drives[part.drive].device, part.number)
        integrity += [
            cmd("integritysetup", "format", "--batch-mode", "--integrity", "crc32c", path),
            cmd("integritysetup", "open", "--integrity", "crc32c", path, integrity_name(part)),
        ]

    arrays: list[Command] = []
    for layer in plan.used_layers:
        members = [f"/dev/mapper/{integrity_name(p)}" for p in parts if p.layer == layer.index]
        level = layer.level.value.removeprefix("raid")
        arrays.append(
            cmd(
                "mdadm",
                "--create",
                md_path(layer),
                "--run",
                "--metadata=1.2",
                MD_HOMEHOST,
                MD_DATA_OFFSET,
                f"--level={level}",
                f"--raid-devices={layer.member_count}",
                *write_safety(layer.level),
                *members,
            )
        )

    mds = [md_path(layer) for layer in plan.used_layers]
    lv = f"/dev/{VG_NAME}/{LV_NAME}"
    return [
        Step("Partition each drive", tuple(partition)),
        Step(
            "Add checksums to every partition, to catch silent corruption",
            tuple(integrity),
            "dm-integrity, in journal mode (integritysetup's default); bitmap mode stays off.",
        ),
        Step(
            "Build the protected layers",
            tuple(arrays),
            "One md array per layer, across the drives that layer spans.",
        ),
        Step(
            "Join the layers into one volume",
            (
                # Old labels on reused space would show through (steps.py).
                *(cmd("wipefs", "--all", md) for md in mds),
                cmd("pvcreate", *mds),
                cmd("vgcreate", VG_NAME, *mds),
                cmd("lvcreate", "--yes", "--extents", "100%FREE", "--name", LV_NAME, VG_NAME),
            ),
            "LVM.",
        ),
        Step(
            "Create the file system",
            (
                cmd("mkfs.btrfs", "--label", FS_LABEL, "--metadata", "dup", lv),
                # systemd mounts it, in the host's namespace and at every boot from
                # now on: a mount made inside the engine's sandbox would stay there.
                cmd("systemctl", "enable", "--now", MOUNT_UNIT, SCRUB_TIMER),
                cmd("btrfs", "subvolume", "create", SHARES),
                # btrfs leaves a new subvolume's root unlabelled; give it the
                # volume's label (selinux/tamarack.fc) so all below inherits it.
                cmd("chcon", DATA_CONTEXT, SHARES),
            ),
            "Btrfs, which checks every block it reads against its checksum.",
        ),
        Step(
            "Keep snapshots of the shares: 24 hourly, 7 daily, 4 weekly, 6 monthly",
            snapshot_commands(),
            "snapper keeps them in shares/.snapshots; the schedule can be changed or "
            "turned off later.",
        ),
        Step(
            "Record the layout on every drive",
            _metadata(plan),
            f"On each drive's small {META_PARTLABEL} partition. Each drive carries the whole "
            "layout, so the pool can be read from any of them.",
        ),
    ]


def snapshot_commands() -> tuple[Command, ...]:
    return (
        cmd(
            "snapper",
            *("--config", SNAPPER_CONFIG, "create-config"),
            *("--template", SNAPPER_CONFIG, "--fstype", "btrfs"),
            SHARES,
        ),
        cmd("systemctl", "enable", "--now", *SNAPPER_TIMERS),
    )


def _metadata(plan: Plan) -> tuple[Command, ...]:
    from .layout import layout_from_plan
    from .steps import metadata_commands

    return metadata_commands(layout_from_plan(plan))


def render(plan: Plan) -> list[str]:
    """Return the command lines, with comments, that would build the plan."""
    warning = "# DESTRUCTIVE: these commands erase every listed drive."
    return render_steps([warning], build_steps(plan))
