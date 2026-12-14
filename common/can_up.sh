#!/usr/bin/env bash
# can_up.sh -- bring the CAN adapter up in listen-only mode for the TA tests.  Run with sudo.
#
#   sudo ./can_up.sh listen     at the inverter: receive only, the adapter never sends or ACKs
#   sudo ./can_up.sh down       switch the adapter off
set -e
MODE="${1:-listen}"
DEV="${CAN_DEV:-can0}"
BITRATE=500000

case "$MODE" in
  listen)
    if ! ip link show "$DEV" >/dev/null 2>&1; then
      echo "$DEV not found. Is the CAN adapter plugged in?  Check: dmesg | grep -i gs_usb"
      exit 1
    fi
    ip link set "$DEV" down
    ip link set "$DEV" type can bitrate $BITRATE loopback off listen-only on
    ip link set "$DEV" up
    ip -details -statistics link show "$DEV"
    ;;
  down)
    ip link set "$DEV" down
    ;;
  *)
    echo "usage: sudo ./can_up.sh listen|down"
    exit 1
    ;;
esac
