#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# A new pool of eight drives: one RAID6 layer across all eight, with a
# write-intent bitmap, surviving two failures. A UPS is required.
. "$(dirname "$0")/lib.sh"
trap cleanup EXIT

make_drives 8 1280  # 1 GiB usable is the minimum, after 18 MiB of reserves
start_engine
printf '[power]\nups = external\n' >> /etc/tamarack/engine.conf
d=("${DRIVES[@]}")
drive create "${d[@]}"
mdadm --wait /dev/md/tk-l1 || :
detail=$(mdadm --detail /dev/md/tk-l1)
grep -q "Raid Level : raid6" <<< "$detail" || fail "not raid6: $detail"
grep -q "Raid Devices : 8" <<< "$detail" || fail "not 8 members: $detail"
[ "$(drive tolerated)" = 2 ] || fail "8 drives should survive two failures"
write_data
check_data
check_ppl
btrfs scrub start -B /srv/tamarack || fail "scrub found errors"
check_avc
