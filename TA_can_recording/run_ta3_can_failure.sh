#!/bin/bash
# TA3 - CAN failure (thesis, Chapter 3, Table 3.1) with the battery connected, fixed timing, no keys to press.
#
#   Before you start: battery ON, normal operation (no BMS error).
#   Run:              ./run_ta3_can_failure.sh
#
#   t = 0 s     recording starts (normal operation)
#   t = 60 s    "PULL BMS CABLE OUT NOW"   -> pull the BMS cable out of socket A of the T-adapter
#   t = 300 s   "PLUG BMS CABLE IN NOW"    -> plug it back in (4 min without CAN)
#   t = 420 s   recording stops, analysis runs automatically
#
# The Pi only listens (CAN listen-only, Modbus read-only). Nothing is sent to the inverter.

IP="INVERTER_IP"     # replace with the IP address of the inverter (Modbus TCP)
BEFORE=60          # seconds of normal operation first
OUT_TIME=240       # seconds with the BMS cable out
AFTER=120          # seconds recorded after the cable is back in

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
    say "TA3 started. Battery must be ON. Pull the BMS cable in ${BEFORE} s."
    sleep $((BEFORE - 10))
    say "Get ready: pull the BMS cable out of socket A in 10 s"
    sleep 10
    say ">>> PULL BMS CABLE OUT NOW <<<   (back in after $((OUT_TIME/60)) min)"
    echo "o"
    sleep $((OUT_TIME - 10))
    say "Get ready: plug the BMS cable back in in 10 s"
    sleep 10
    say ">>> PLUG BMS CABLE BACK IN NOW <<<"
    echo "i"
    sleep $AFTER
    say "TA3 finished. Nothing more to do."
    echo "q"
) | python3 ta_capture.py "$IP" --label TA3_can_failure

RUN=$(ls -d logs/TA3_can_failure/*_ta_capture | tail -1)
python3 ta_analyse.py "$RUN" > /dev/null 2>&1
echo
echo "  Results: $RUN/analysis/summary.txt"
sed -n '/^4  EVENTS/,/^6  /p' "$RUN/analysis/summary.txt"
