#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Two-drive protection (decided Nov 24, 2026): a 4-drive pool grows to 5
# drives, which turns its single parity into double parity (RAID6) without
# restriping, then to 6, which reshapes it. A UPS is required for both, with
# no option that skips it. Then two drives are pulled from under the running
# pool and every file is still there.
. "$(dirname "$0")/lib.sh"
trap cleanup EXIT

make_drives 6 1536  # 1 GiB usable is the minimum, after 18 MiB of reserves
start_engine
d=("${DRIVES[@]}")
drive create "${d[0]}" "${d[1]}" "${d[2]}" "${d[3]}"
mdadm --wait /dev/md/tk-l1 || :
write_data
drive confirm-backup

# The VM has no UPS: a fifth drive is refused, even with no-ups.
refused=$(drive add "${d[4]}" 2>&1) && fail "a fifth drive was added without a UPS"
grep -q "UpsRequired" <<< "$refused" || fail "expected UpsRequired, got: $refused"
[ "$(drive tolerated)" = 1 ] || fail "the refused plan changed the pool"

# The administrator's word that a UPS protects the machine.
printf '[power]\nups = external\n' >> /etc/tamarack/engine.conf

level() { mdadm --detail /dev/md/tk-l1 | sed -n 's/^ *Raid Level : //p'; }
members() { mdadm --detail /dev/md/tk-l1 | sed -n 's/^ *Raid Devices : //p'; }
layout() { mdadm --detail /dev/md/tk-l1 | sed -n 's/^ *Layout : //p'; }

drive add "${d[4]}"
[ "$(level)" = raid6 ] || fail "layer 1 is $(level), not raid6, with 5 drives"
[ "$(members)" = 5 ] || fail "layer 1 has $(members) members, not 5"
echo "layout after the conversion: $(layout)"
[ "$(drive tolerated)" = 2 ] || fail "5 drives should survive two failures"
check_data
check_ppl  # RAID6 keeps a bitmap instead (see lib.sh)

drive add "${d[5]}"
[ "$(level)" = raid6 ] && [ "$(members)" = 6 ] || fail "layer 1 is $(level) with $(members) members"
case "$(layout)" in
    *-6) fail "layer 1 kept the conversion's $(layout) layout through the reshape" ;;
esac
[ "$(drive tolerated)" = 2 ] || fail "6 drives should survive two failures"
check_data
check_ppl
btrfs scrub start -B /srv/tamarack || fail "scrub found errors"

# Pull two drives from under the running pool.
pull() {
    echo 1 > "/sys/block/$(basename "$1")/device/delete"
    udevadm settle
    # md only notices when I/O to the member fails.
    dd if=/dev/urandom of=/srv/tamarack/shares/poke bs=1M count=32 oflag=direct conv=fsync status=none
    rm -f /srv/tamarack/shares/poke
}
pull "${d[1]}"
[ "$(drive health)" = degraded ] || fail "the pool should be degraded with a drive pulled"
[ "$(drive tolerated-now)" = 1 ] || fail "with one drive gone, RAID6 should survive one more"
check_data
pull "${d[3]}"
[ "$(drive tolerated-now)" = 0 ] || fail "with two drives gone, nothing more can fail"
check_data
check_avc
