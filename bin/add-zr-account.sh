#!/bin/bash
# Add a new logged-in ZR account to the multi-account bot setup.
#
# Usage: add-zr-account.sh <pair_id> <source_profile_dir>
#   pair_id 2 → workers 3+4 (2nd ZR account)
#   pair_id 3 → workers 5+6 (3rd)
#   pair_id 4 → workers 7+8 (4th)
#   pair_id 5 → workers 9+10 (5th)
#
# The source_profile_dir must be a Chromium/Chrome profile dir that has already
# been logged into ZipRecruiter as the new account. The script clones it into
# the two worker profile dirs, bumps WORKER_TOTAL, restarts existing workers
# (to re-shard keywords), and brings up the new account's two workers.
set -e

PAIR=${1:-}
SRC=${2:-}

if [ -z "$PAIR" ] || [ -z "$SRC" ]; then
  echo "usage: $0 <pair_id> <src_profile_dir>"
  echo "  pair_id 2 → workers 3+4; 3 → 5+6; 4 → 7+8; 5 → 9+10"
  exit 1
fi

case "$PAIR" in
  2) W1=3; W2=4 ;;
  3) W1=5; W2=6 ;;
  4) W1=7; W2=8 ;;
  5) W1=9; W2=10 ;;
  *) echo "ERROR: pair_id must be 2-5"; exit 1 ;;
esac

if [ ! -d "$SRC" ]; then
  echo "ERROR: source profile dir not found: $SRC"
  exit 1
fi

# Sanity-check: a logged-in profile has a Cookies file with content
COOKIES="$SRC/Default/Cookies"
if [ ! -f "$COOKIES" ] || [ "$(stat -c%s "$COOKIES" 2>/dev/null || echo 0)" -lt 10000 ]; then
  echo "WARN: $COOKIES is missing or tiny ($([ -f "$COOKIES" ] && stat -c%s "$COOKIES" || echo 0) bytes)."
  echo "      Are you sure you logged into ziprecruiter.com with this profile?"
  read -p "Proceed anyway? [y/N] " ans
  [ "$ans" != "y" ] && exit 1
fi

DEST_W1=/home/mikeeshattuk/zr-bot/profile-$W1
DEST_W2=/home/mikeeshattuk/zr-bot/profile-$W2

echo "=== copy profile into worker $W1 + $W2 ==="
rm -rf "$DEST_W1" "$DEST_W2"
cp -a "$SRC" "$DEST_W1"
cp -a "$SRC" "$DEST_W2"
find "$DEST_W1" "$DEST_W2" -maxdepth 2 \( -name "Singleton*" -o -name "lockfile" \) -delete 2>/dev/null

NEW_TOTAL=$W2
echo "=== set ZR_WORKER_TOTAL=$NEW_TOTAL in systemd unit ==="
sudo sed -i "s|Environment=ZR_WORKER_TOTAL=.*|Environment=ZR_WORKER_TOTAL=$NEW_TOTAL|" /etc/systemd/system/zr-worker@.service
sudo systemctl daemon-reload

echo "=== update selfheal.py WORKERS list ==="
python3 <<EOF
from pathlib import Path
import re
p = Path("/home/mikeeshattuk/zr-bot/selfheal.py")
s = p.read_text()
new_list = "[" + ", ".join(str(n) for n in range(1, $NEW_TOTAL + 1)) + "]"
s = re.sub(r"^WORKERS\s*=\s*\[[^\]]+\]", f"WORKERS    = {new_list}", s, count=1, flags=re.M)
p.write_text(s)
print(f"  WORKERS = {new_list}")
EOF

echo "=== restart workers 1..$((W2 - 2)) to re-shard keywords ==="
for n in $(seq 1 $((W2 - 2))); do
  sudo systemctl restart "zr-worker@${n}.service"
done

echo "=== enable + start workers $W1 + $W2 ==="
sudo systemctl enable "zr-worker@${W1}.service" "zr-worker@${W2}.service" 2>&1 | tail -2
sudo systemctl start "zr-worker@${W1}.service" "zr-worker@${W2}.service"
sleep 6

echo "=== status ==="
for n in $(seq 1 $W2); do
  echo "  zr-worker@$n: $(systemctl is-active "zr-worker@${n}.service")"
done
echo ""
echo "Done. Pair $PAIR (workers $W1+$W2) added. WORKER_TOTAL=$NEW_TOTAL."
echo "Watch: tail -F /home/mikeeshattuk/zr-bot/worker-${W1}.log /home/mikeeshattuk/zr-bot/worker-${W2}.log"
