#!/bin/bash
# TA2 - battery start-up (thesis, Chapter 3, Table 3.1), fixed timing, no keys to press.
#
#   Before you start: battery OFF, display shows BMS error.
#   Run:              ./run_ta2_battery_startup.sh
#
#   t = 0 s     recording starts (battery still OFF)
#   t = 60 s    "SWITCH BATTERY ON NOW"  -> you switch the battery on
#   t = 300 s   recording stops, analysis runs automatically
#
# The Pi only listens (CAN listen-only, Modbus read-only). Nothing is sent to the inverter.

IP="INVERTER_IP"     # replace with the IP address of the inverter (Modbus TCP)
OFF_TIME=60        # seconds with battery off before switching on
ON_TIME=240        # seconds recorded after switching on

cd "$(dirname "$0")"
sudo ../common/can_up.sh listen > /dev/null || { echo "CAN setup failed"; exit 1; }

say() {   # big message on the screen
    echo "" > /dev/tty
    echo "  ################################################################" > /dev/tty
    echo "  ##  $1" > /dev/tty
    echo "  ################################################################" > /dev/tty
    echo "" > /dev/tty
}

# The timed marks are fed to ta_capture.py exactly as if typed.
(
    say "TA2 started. Battery must be OFF. Switch it ON in ${OFF_TIME} s."
    sleep $((OFF_TIME - 10))
    say "Get ready: switch the battery ON in 10 s"
    sleep 10
    say ">>> SWITCH BATTERY ON NOW <<<"
    echo "n"
    sleep $ON_TIME
    say "TA2 finished. Nothing more to do."
    echo "q"
) | python3 ta_capture.py "$IP" --label TA2_battery_startup

RUN=$(ls -d logs/TA2_battery_startup/*_ta_capture | tail -1)
python3 ta_analyse.py "$RUN" > /dev/null 2>&1
echo
echo "  Results: $RUN/analysis/summary.txt"
sed -n '/^4  EVENTS/,/^6  /p' "$RUN/analysis/summary.txt"
