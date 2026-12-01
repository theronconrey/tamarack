#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The Cockpit page on a real pool: Cockpit lists the package, an ordinary
# user (as the page runs) can read every property it shows, and the page's
# own logic, fed those properties, says the pool is protected and fills the
# Drives, Shares and Activity tabs. Shares are created, changed and removed,
# and a plugged-in drive's add is planned and reviewed, with the exact
# requests the page sends.
. "$(dirname "$0")/lib.sh"
trap cleanup EXIT

make_drives 2 3072
start_engine
d=("${DRIVES[@]}")
drive create "${d[0]}" "${d[1]}"
write_data

# Send the engine what the page's share form sends (as root: in Cockpit,
# administrative access; polkit decides either way).
page_share() {  # JSON {"form", "user", "existing"} -> SetShare
    node "$HERE/page-share.js" | python3 -c '
import json, sys
import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib
r = json.load(sys.stdin)
options = {k: GLib.Variant(v["t"], v["v"]) for k, v in r["options"].items()}
Gio.bus_get_sync(Gio.BusType.SYSTEM, None).call_sync(
    "io.github.theronconrey.Tamarack1", "/io/github/theronconrey/Tamarack1",
    "io.github.theronconrey.Tamarack1.Manager", "SetShare",
    GLib.Variant("(sa{sv})", (r["name"], options)), None, 0, 60_000, None)
'
}
echo '{"form": {"name": "photos", "clients": "192.0.2.0/24\n198.51.100.7", "readOnly": false},
       "user": {"id": 1000, "gid": 1000}}' | page_share || fail "the page's new-share request was refused"
[ "$(stat -c %u:%g /srv/tamarack/shares/photos)" = 1000:1000 ] \
    || fail "a new share's folder should belong to the signed-in user"
grep -q "^/srv/tamarack/shares/photos .*198.51.100.7/32(rw," /etc/exports.d/tamarack.exports \
    || { cat /etc/exports.d/tamarack.exports >&2; fail "photos not exported as the form asked"; }

snapper --config tamarack create --description "before the test" || fail "snapper could not take a snapshot"

cockpit-bridge --packages | grep -qw tamarack || fail "Cockpit does not list the tamarack page"

id tk-viewer >/dev/null 2>&1 || useradd --no-create-home --shell /sbin/nologin tk-viewer
props=$(setpriv --reuid tk-viewer --regid tk-viewer --clear-groups python3 - <<'PY'
import json
import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib
bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
reply = bus.call_sync(
    "io.github.theronconrey.Tamarack1", "/io/github/theronconrey/Tamarack1",
    "org.freedesktop.DBus.Properties", "GetAll",
    GLib.Variant("(s)", ("io.github.theronconrey.Tamarack1.Manager",)),
    None, 0, 30_000, None)
print(json.dumps(reply.unpack()[0]))
PY
) || fail "an ordinary user cannot read the engine's properties"
echo "$props" | python3 -c 'import json,sys; s=json.loads(json.load(sys.stdin)["Space"]); assert s["used"] > 0 and s["free"] > 0, s' \
    || fail "Space does not describe the mounted volume"
banner=$(echo "$props" | node "$HERE/page-banner.js") || fail "the page logic failed"
echo "page says: $banner"
[ "$banner" = "ok: Your data is protected" ] || fail "the page should say the data is protected, not: $banner"

tabs=$(echo "$props" | node "$HERE/page-tabs.js") || fail "the tabs' logic failed"
echo "tabs show: $tabs"
echo "$tabs" | python3 -c '
import json, sys
t = json.load(sys.stdin)
assert [d["label"] for d in t["drives"]] == ["Drive 1", "Drive 2"], t["drives"]
# scsi_debug and LIO drives report no SMART data: "Health unknown", not "Healthy".
assert all(d["state"] in ("Healthy", "Health unknown") for d in t["drives"]), t["drives"]
assert all(d["model"] and d["holds"] for d in t["drives"]), t["drives"]
assert t["advice"] is not None, "no upgrade advice"
assert [s["name"] for s in t["shares"]] == ["photos"], t["shares"]
assert t["shares"][0]["address"].endswith(":/srv/tamarack/shares/photos"), t["shares"]
assert t["history"][0]["title"] == "Set up the pool" and t["history"][0]["result"] == "Done", t["history"]
assert t["snapshots"] and t["snapshots"][0]["label"] == "before the test", t["snapshots"]
assert t["schedule"].startswith("A snapshot of your shares every hour"), t["schedule"]
# Advanced: the real array, read from sysfs by the engine, as an ordinary user sees it.
a = t["advanced"]
(layer,) = a["layers"]
assert layer["device"] == "/dev/md/tk-l1" and layer["kernelName"].startswith("md"), layer
assert layer["tone"] in ("ok", "working"), layer  # the first sync may still be running
assert [m["name"] for m in layer["members"]] == ["tk-d1-p2", "tk-d2-p2"], layer["members"]
assert all(m["where"] and m["stateText"] == "Working" for m in layer["members"]), layer["members"]
assert layer["missing"] == [], layer
assert layer["policy"].startswith("Partial parity log"), layer
assert [d["holds"] for d in a["drives"]] == ["Part of layer 1"] * 2, a["drives"]
assert json.loads(a["record"])["format"] == "tamarack-layout"
' || fail "the Drives, Shares, Activity or Advanced tab is wrong"

# Edit: the page sends the share it read, with only "what they can do" changed.
echo "$props" | python3 -c '
import json, sys
share = json.loads(json.load(sys.stdin)["Shares"])[0]
print(json.dumps({"form": {"clients": "\n".join(share["clients"]), "readOnly": True},
                  "user": {"id": 0, "gid": 0}, "existing": share}))
' | page_share || fail "the page's edit request was refused"
grep -q "^/srv/tamarack/shares/photos .*198.51.100.7/32(ro," /etc/exports.d/tamarack.exports \
    || { cat /etc/exports.d/tamarack.exports >&2; fail "photos should be read-only now"; }
[ "$(stat -c %u:%g /srv/tamarack/shares/photos)" = 1000:1000 ] || fail "an edit changed the owner"

# The schedule form: what the page sends, as root (administrative access).
node -e '
const S = require("/usr/share/cockpit/tamarack/status.js");
process.stdout.write(JSON.stringify(S.scheduleRequest({ hourly: "48", daily: "7", weekly: "0", monthly: "12" })));
' | python3 -c '
import json, sys
import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib
Gio.bus_get_sync(Gio.BusType.SYSTEM, None).call_sync(
    "io.github.theronconrey.Tamarack1", "/io/github/theronconrey/Tamarack1",
    "io.github.theronconrey.Tamarack1.Manager", "SetSnapshotSchedule",
    GLib.Variant("(a{su})", (json.load(sys.stdin),)), None, 0, 60_000, None)
' || fail "the page's schedule request was refused"
snapper --config tamarack get-config | grep -Eq "^TIMELINE_LIMIT_HOURLY[^0-9]*48[[:space:]]*$" \
    || { snapper --config tamarack get-config >&2; fail "snapper did not get the new schedule"; }

# Restore: a file deleted after the snapshot comes back next to where it
# was, from the snapshot, through the engine (as the page asks it).
victim=$(ls /srv/tamarack/shares/test | head -1)
want=$(sha256sum "/srv/tamarack/shares/test/$victim" | cut -d" " -f1)
rm "/srv/tamarack/shares/test/$victim"
restored=$(python3 - "$victim" <<'PY'
import json, sys
import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib
bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
def call(method, args, sig):
    return bus.call_sync("io.github.theronconrey.Tamarack1", "/io/github/theronconrey/Tamarack1",
        "io.github.theronconrey.Tamarack1.Manager", method, GLib.Variant(sig, args),
        None, 0, 120_000, None).unpack()
props = bus.call_sync("io.github.theronconrey.Tamarack1", "/io/github/theronconrey/Tamarack1",
    "org.freedesktop.DBus.Properties", "Get",
    GLib.Variant("(ss)", ("io.github.theronconrey.Tamarack1.Manager", "Snapshots")),
    None, 0, 30_000, None).unpack()[0]
number = json.loads(props)[0]["number"]
(listing,) = call("BrowseSnapshot", (number, "test"), "(us)")
names = [e["name"] for e in json.loads(listing)["entries"]]
assert sys.argv[1] in names, names
(restored,) = call("RestoreFromSnapshot", (number, "test/" + sys.argv[1]), "(us)")
print(restored)
PY
) || fail "the restore failed"
echo "restored as: $restored"
case "$restored" in "test/$victim (from "*")") ;; *) fail "unexpected restored name: $restored" ;; esac
[ "$(sha256sum "/srv/tamarack/shares/$restored" | cut -d" " -f1)" = "$want" ] \
    || fail "the restored file differs from the one in the snapshot"
[ ! -e "/srv/tamarack/shares/test/$victim" ] || fail "the restore wrote over the original name"

# Stop sharing: the export goes, the files stay.
gdbus call --system --dest io.github.theronconrey.Tamarack1 --object-path /io/github/theronconrey/Tamarack1 \
    --method io.github.theronconrey.Tamarack1.Manager.RemoveShare photos >/dev/null || fail "RemoveShare failed"
grep -q "/photos " /etc/exports.d/tamarack.exports && fail "photos is still exported"
[ -d /srv/tamarack/shares/photos ] || fail "stopping a share must keep its folder"
# Hot-plug: a drive plugged in while the engine runs is announced on the
# bus (DriveAppeared), and Candidates shows it as one that may join.
monitor_log=/var/tmp/tamarack-monitor
timeout 40 gdbus monitor --system --dest io.github.theronconrey.Tamarack1 > "$monitor_log" 2>&1 &
monitor=$!
sleep 2
pool=("${DRIVES[@]}")
make_file_drives 3072  # as large as the pool's drives, so a plan can add it
plugged=${DRIVES[0]}
DRIVES=("${pool[@]}" "$plugged")  # cleanup wipes every drive this test made
for _ in $(seq 30); do
    grep -q "DriveAppeared ('$plugged'" "$monitor_log" && break
    sleep 1
done
kill "$monitor" 2>/dev/null || :
grep -q "DriveAppeared ('$plugged'" "$monitor_log" \
    || { cat "$monitor_log" >&2; fail "plugging in $plugged was not announced"; }
# Read Candidates as JSON: gdbus prints a string holding an apostrophe with
# every double quote escaped, so grepping its output for JSON text misses.
candidates=$(python3 - <<'PY'
import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib
bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
reply = bus.call_sync(
    "io.github.theronconrey.Tamarack1", "/io/github/theronconrey/Tamarack1",
    "org.freedesktop.DBus.Properties", "Get",
    GLib.Variant("(ss)", ("io.github.theronconrey.Tamarack1.Manager", "Candidates")),
    None, 0, 30_000, None)
print(reply.unpack()[0])
PY
) || fail "Candidates can't be read"
echo "$candidates" | python3 -c '
import json, sys
found = [c for c in json.load(sys.stdin) if c["device"] == sys.argv[1]]
assert found and found[0]["verdict"] in ("suggest", "warn"), found
' "$plugged" || { echo "$candidates" >&2; fail "$plugged is not in Candidates as a drive that may join"; }
# Adding it from the page: the page's own plan request, its review of the
# engine's real plan, then Execute with the page's options. With no UPS in
# the VM and no backup confirmed, the engine must refuse both times and run
# nothing, with the error names the page turns into its two fixes.
page_plan() { node "$HERE/page-plan.js" "$@"; }
plan_json=$(page_plan call add "$plugged" | python3 -c '
import json, sys
import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib
method, signature, args = json.load(sys.stdin)
bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
def call(path, iface, name, params):
    return bus.call_sync("io.github.theronconrey.Tamarack1", path, iface, name, params,
                         None, 0, 60_000, None).unpack()
(path,) = call("/io/github/theronconrey/Tamarack1", "io.github.theronconrey.Tamarack1.Manager",
               method, GLib.Variant("(" + signature + ")", tuple(args)))
(plan,) = call(path, "org.freedesktop.DBus.Properties", "GetAll",
               GLib.Variant("(s)", ("io.github.theronconrey.Tamarack1.Plan",)))
(manager,) = call("/io/github/theronconrey/Tamarack1", "org.freedesktop.DBus.Properties", "GetAll",
                  GLib.Variant("(s)", ("io.github.theronconrey.Tamarack1.Manager",)))
print(json.dumps({"path": path, "plan": plan, "manager": manager}))
') || fail "the page's add request was refused"
plan_path=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["path"])' <<< "$plan_json")
page_plan review add <<< "$plan_json" | python3 -c '
import json, sys
r = json.load(sys.stdin)
plugged = sys.argv[1]
assert r["title"] == "Add a drive to your pool", r
assert [e["device"] for e in r["erases"]] == [plugged], r["erases"]
assert r["before"].startswith("Now: ") and r["after"].startswith("After: "), r
assert r["steps"] and all(s["title"] and s["commands"] for s in r["steps"]), r["steps"]
assert r["confirm"].endswith(plugged), r["confirm"]
' "$plugged" || fail "the page can't review the engine's add plan"
execute_as_page() {  # typed no_ups -> the D-Bus error name, or "ran"
    page_plan options "$1" "$2" | python3 -c '
import json, sys
import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib
path, digest = sys.argv[1], sys.argv[2]
options = {k: GLib.Variant(v["t"], v["v"]) for k, v in json.load(sys.stdin).items()}
try:
    Gio.bus_get_sync(Gio.BusType.SYSTEM, None).call_sync(
        "io.github.theronconrey.Tamarack1", path, "io.github.theronconrey.Tamarack1.Plan", "Execute",
        GLib.Variant("(sa{sv})", (digest, options)), None, 0, 60_000, None)
    print("ran")
except GLib.Error as e:
    print(Gio.DBusError.get_remote_error(e))
' "$plan_path" "$(python3 -c 'import json,sys; print(json.load(sys.stdin)["plan"]["Digest"])' <<< "$plan_json")"
}
refused=$(execute_as_page "$plugged" false)
[ "$(page_plan error "$refused" | python3 -c 'import json,sys; print(json.load(sys.stdin)["fix"])')" = no-ups ] \
    || fail "with no UPS, Execute gave $refused, which the page doesn't offer to go ahead without a UPS for"
refused=$(execute_as_page "$plugged" true)
[ "$(page_plan error "$refused" | python3 -c 'import json,sys; print(json.load(sys.stdin)["fix"])')" = backup ] \
    || fail "with no backup confirmed, Execute gave $refused, which the page doesn't ask for a backup for"
gdbus call --system --dest io.github.theronconrey.Tamarack1 --object-path "$plan_path" \
    --method io.github.theronconrey.Tamarack1.Plan.Discard >/dev/null || fail "Discard failed"
[ "$(drive tolerated)" = 1 ] || fail "the pool changed"
[ "$(lsblk -n -o NAME "$plugged" | wc -l)" -eq 1 ] || fail "a refused plan partitioned $plugged"
check_avc
