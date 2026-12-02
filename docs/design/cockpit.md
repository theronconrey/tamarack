<!-- SPDX-License-Identifier: GPL-3.0-or-later -->

# Tamarack in Cockpit: design

Status: **the Overview and the Drives, Shares, Snapshots and Activity tabs
are built**, and so are the guided changes: setting up the pool, adding a
drive, replacing one and rebuilding onto a new one
(`data/cockpit/tamarack/`, package `tamarack-cockpit`). The page also
changes shares, the snapshot schedule, restores from a snapshot, and
continues or cancels a paused job. The Advanced tab shows what's under the
hood, read only.

## Who it is for

The owner of the box, who should never need to know what md, PPL or a
bitmap is. The page answers three questions at a glance: is my data safe,
how much space do I have, and what should I do next. Everything else is one
click deeper.

## Rules

- Never ask the owner a storage-engineering question.
- One banner, one sentence, one action. "Critical" never appears without
  its action.
- Every change shows its plan in plain words (the exact commands one click
  away), is checked again before it runs, needs the bay typed before
  anything is erased, then the admin password (polkit).
- The page shows only what the engine confirmed, and talks only to the
  engine over D-Bus: never to disks, md or LVM.
- Status is never colour alone: an icon and words too. Touch targets at
  least 44 px; it works at phone width.
- Engine text goes in with `textContent`, never as HTML; no inline styles or
  scripts (Cockpit's content security policy refuses them anyway).

## Where it lives

- **Installed as a package on any Fedora machine:** its own menu entry,
  "Tamarack", next to Cockpit's Storage page.
- **On the Tamarack appliance (the bootc image):** the entry is "Storage" and
  it is the only storage page; Cockpit's own Storage page is hidden and its
  low-level view moves into Tamarack's Advanced section. The mechanism
  (Cockpit's manifest overrides) is to be confirmed when the image is built.

Inside, the heading says "Storage", with "Managed by Tamarack" beside it.

## The Overview (built)

- **Banner**, worked out in `status.js` in this order: no pool yet; a job
  running (its step, "keep the power on"); a job waiting for a person
  (Continue, and Cancel when the engine would accept it, cancelling only
  after a second click; a command nobody can check sends a person to a
  terminal instead, never a storage question on the page); a
  drive failed or missing (which one, what size to buy, one action); a
  drive wearing out; one drive only (not protected against its failure);
  85% and 95% full (add space soon, now); otherwise "Your data is
  protected".
- **Drives**, in the layout's order as "Drive 1…N" with size and health in
  words. Bays replace them at hardware bring-up, when slot numbers are
  known.
- **Space**: free of total for your files, and a bar of your files, free,
  what keeps your data safe and space waiting for a partner drive, worked
  out from the layout and the engine's `Space` property.
- **Looking after your data**: the snapshot schedule, the last backup
  confirmation, and power.

The banner stays above the tabs on every tab: the box's state is never
one click away.

## Drives (built)

- **Best next upgrade**: the single change that adds the most space for
  your files, then the others, each with its gain. The engine's `Upgrades`
  property works these out with the real add and replace planners on a
  drive that isn't there, so the number matches the plan a real change
  would show. The size offered is the pool's largest drive: a bigger one
  adds nothing more by itself. With every drive the same size, it says one
  larger drive isn't enough.
- **One card per drive**: health in words, model, serial number,
  temperature (with "running hot" above about 55 °C for a hard drive, 70 °C
  for an SSD), age from power-on hours, how much of the pool it holds and
  any space waiting for a partner drive. From the engine's `Drives`
  property (UDisks2 data).

**Other drives** (built): drives that are connected but not in the pool,
each with what the engine made of it: "Ready to add", "Can be added" with
its warnings (existing data in words), or "Can't be used" with the reason.
A drive that may join brings a banner when nothing more urgent is showing;
with a drive missing, the failed-drive banner says how to rebuild onto a
new one that is large enough. Adding is still a command until the guided
flow exists.

## Shares (built)

One card per share: whether clients can change files, the "ways to open"
chips (only "Linux computers" over NFS so far), the address to connect to
(from the engine's `HostName`), who can connect, and "Who you are trusting":
the engine's own security notes, flagged when a share is open to a wide
range of addresses.

**Changing shares.** "New share" opens a form with three questions: a
name, who can connect (one address, network or computer name per line) and
whether they can change files or only open them. Everything else has a
safe default: root on a client counts as nobody, and a new share's folder
belongs to the person signed in to Cockpit. Before saving, the form shows
the same "Who you are trusting" notes the card will (a Python test keeps
the wording in step with `tamarack.shares`). Each card has Edit, which keeps
the share's owner and squashing, and "Stop sharing", confirmed in place,
which says the files stay. The calls go through Cockpit's administrative
access when it is on; polkit (`…tamarack.share`) decides either way, and a
refusal is explained in words. The VM test sends the engine the page's exact
requests: create, edit, stop.

## Snapshots (built)

- **Schedule** in one sentence ("A snapshot of your shares every hour,
  thinned out as it ages: kept for 24 hours, 7 days, 4 weeks and 6
  months"), with Change: how many hourly, daily, weekly and monthly
  snapshots to keep, whole numbers, all 0 turning snapshots off. Saved with
  `SetSnapshotSchedule` (polkit `…tamarack.configure`).
- **The list**, newest first, from the engine's `Snapshots` property, which
  reads snapper's own `info.xml` for each snapshot (no command runs): when,
  and whether it was scheduled or taken by hand with a description. One
  line says snapshots live on the same drives, so they are not a backup.
- **Look inside** a snapshot: its folders with a breadcrumb back up, and
  Restore on each file and folder. A restore puts a copy next to the
  original, named with the snapshot's time (`notes (from 2026-11-20
  14.00).txt`), and never overwrites anything; the page says where it went.
  Links are listed but not restored on their own. Both browsing and
  restoring need the `…tamarack.restore` polkit action, because a snapshot
  holds every user's files (engine design, section 5).

## Activity (built)

Jobs waiting for a person first, then the history, newest first, from the
engine's `JobHistory` (the job journals): what ran in words ("Added a
drive"), when, how it ended, and the space before and after. Alerts go to
the system log for now, with a link to Cockpit's Logs page; email comes
later.

## How it is built

`status.js` holds all of that as pure functions; `tests/cockpit/` runs it
under node in CI, and the `cockpit` VM test feeds it a real pool's
properties, read as an ordinary user.

## Guided changes (built)

Setting up the pool, adding a drive, replacing one and rebuilding onto a
new one all go the same way, in one panel under the banner:

1. **Start.** With no pool, the banner's "Set up storage" lists the
   connected drives as the engine judged them (`Candidates`): the ones it
   suggests start ticked, ones with warnings can be ticked, ones it refuses
   are shown with the reason and can't be. One line says what the number
   of drives means for protection. A new drive's banner offers "Add it to
   the pool", and each usable drive under Other drives has "Add to the
   pool". A pool drive's card offers "Replace with another drive" onto a
   connected drive at least as large, and a missing drive's card (and the
   failed-drive banner, when such a drive is connected) "Rebuild onto it".
2. **The plan.** The engine makes it (`PlanCreate`, `PlanAdd`,
   `PlanReplace`, `PlanRebuild`; polkit `…tamarack.read`), and the page
   shows it in words: space for your files and protection now and after,
   the engine's warnings under "Before you go ahead", each step with its
   note, and "Show the exact commands" with every command as it will run.
   One line says what to expect while it runs.
3. **Confirm.** The drives to be erased are listed by size, model and
   name; the button stays off until the person has typed exactly those
   names (`/dev/sde`). "Don't do it" discards the plan.
4. **Run.** `Execute` goes through Cockpit's administrative access, and
   polkit asks for the admin password (`…tamarack.create`, `add-drive`,
   `replace-drive`). From there the banner follows the job.

When the engine refuses, the page says why and offers the one thing that
lets it go ahead: no UPS connected ("Go ahead without a UPS", which sends
`no-ups`), no backup confirmed in the last 7 days ("I have a recent
backup", `ConfirmBackup`), or the pool or a drive changed since the plan was
made ("Make a new plan"). Anything else is said in words. The VM test plans
adding a plugged-in drive with the page's own request, reviews the engine's
real plan with the page's code, and checks that Execute with the page's
options is refused for the UPS and then the backup, with the error names
the page turns into those two offers, before discarding the plan.

## Advanced (built)

For whoever needs to look under the hood. Nothing on it changes anything,
and it still says things in words first, with the technical names beside
them.

- **Layers:** each layer's md array as the kernel sees it, from the
  engine's `Arrays` property (read from sysfs every minute; no command
  runs): what it is ("RAID 5: parity across the drives"), its device and
  kernel name, the size on each drive, the partial parity log, and what md
  is doing in words ("Rebuilding onto a drive, 25% done", "Running without
  one of its drives", "Not running: the array isn't assembled"). Each
  member is listed by its dm-integrity mapping name and where it lives
  ("tk-d2-p2 · Drive 2, partition 2 (/dev/sdb2)"), with its state and any
  read errors md corrected; members the layout expects but md lacks are
  listed as missing.
- **Drives:** device, identity (WWN or serial, as the layout records it),
  model, serial, SMART health with its detail, temperature, power-on hours,
  and which layers it is part of.
- **Layout record:** the JSON kept on every drive's tk-meta partition,
  one click away.
- **If Tamarack itself is gone:** that everything is standard Linux storage,
  and where the recovery steps are: installed with the engine at
  `/usr/share/doc/tamarack-engine/recovery.md`, and online.
- **Other tools:** Cockpit's own Storage page and the engine's log.

The VM test reads the Advanced tab's data on a real pool as an ordinary
user, through the page's own logic.

On the appliance, Cockpit's own Storage page is hidden and this tab is where
its low-level view lives; how is to be settled with the image.
Mockups of all of these, and the ideas taken from Drobo's dashboard (the
box as the interface, a small vocabulary of states tied to physical
actions, honest capacity, long jobs that set expectations), are in the
project's design notes.
