#!/bin/sh
# Nightly export of the GNS3 master VM into the template store (run from cron on a host that reaches the ESXi and the share).
#
#   17 3 * * * $HOME/gns3-master/gns3-master-nightly.sh
#
# Settings come from the environment or ~/gns3-master/nightly.env (KEY=value lines); nothing secret is written to a log:
#   ESXI_PASSWORD_FILE  file with the ESXi password (default ~/kiwi-setup/esxi83.pw)
#   ESXI_HOST           default 10.20.20.83         MASTER_VM  default 188-GNS3-Master-VM
#   STORE_SSH           user@host that has the share mounted (e.g. junioradmin@10.20.20.172)
#   STORE_DIR           path of the store on that host (default /mnt/esxi_templates)
#   STORE_SSH_KEY       private key for STORE_SSH
#   PYTHON              default python3
# One run at a time (flock); the .ova in the work folder is deleted after a successful run; the newest 14 logs stay.
set -u

DIR=${GNS3_MASTER_DIR:-$HOME/gns3-master}
[ -f "$DIR/nightly.env" ] && . "$DIR/nightly.env"
LOGS=$DIR/logs
mkdir -p "$LOGS" "$DIR/out"

exec 9>"$DIR/.lock"
if ! flock -n 9; then
    echo "another export is running" >&2
    exit 0
fi

ESXI_PASSWORD=$(cat "${ESXI_PASSWORD_FILE:-$HOME/kiwi-setup/esxi83.pw}") || exit 1
export ESXI_PASSWORD
LOG=$LOGS/$(date +%Y%m%d-%H%M%S).log

"${PYTHON:-python3}" -u "$DIR/gns3_master_export.py" \
    --host "${ESXI_HOST:-10.20.20.83}" --vm "${MASTER_VM:-188-GNS3-Master-VM}" \
    --out "$DIR/out" --publish \
    --store-ssh "${STORE_SSH:?set STORE_SSH}" --store-dir "${STORE_DIR:-/mnt/esxi_templates}" \
    ${STORE_SSH_KEY:+--ssh-key "$STORE_SSH_KEY"} >"$LOG" 2>&1
STATUS=$?
if [ "$STATUS" = 0 ]; then
    rm -f "$DIR"/out/*.ova "$DIR"/out/*.yml
else
    echo "export failed with exit $STATUS, see $LOG" >&2
fi
# keep the newest 14 logs
ls -1t "$LOGS"/*.log 2>/dev/null | tail -n +15 | while read -r old; do rm -f "$old"; done
exit "$STATUS"
