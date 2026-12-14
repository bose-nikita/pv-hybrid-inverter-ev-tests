# pv-hybrid-inverter-ev-tests

Python scripts for the inverter tests in Chapter 3 of the bachelor's thesis
*PV Hybrid Inverter as an Integrated Charging Point for an Optimised Home Energy Ecosystem*
(Nikita Bose, Technische Hochschule Ingolstadt, 2026).

The tests examine whether the battery port of a transformerless hybrid inverter
(Solarwatt Inverter vision three, 10 kW) can set a voltage, as a DC
charging station must do during the PreCharge, or only regulate a current on a voltage that the
battery provides. The scripts ran on a Raspberry Pi that talked to the unmodified inverter over
Modbus TCP and, for the TA tests, listened to the CAN bus between the battery BMS and the inverter
through a T-adapter.

## Tests and scripts (Table 3.1 of the thesis)

| Test | What it does | Script | Evaluation |
|---|---|---|---|
| T12 – Register map | Reads the relevant Modbus registers (identity, control block, limits, battery values) for comparison with the register table of the manufacturer | `T12_register_map/t12_register_map.py` | printed output |
| T13 – Step response | Changes the battery power setpoint (register 46003) in steps of up to 6 kW (`--big`) and records the battery power | `T13_step_response/t13_step_response.py` | `analysis/plot_step_response.py` |
| T16 – Power sweep | Setpoints from −6 kW to +6 kW in 1 kW steps, 15 s each; records delivered power and port voltage | `T16_power_sweep/t16_power_sweep.py` | `analysis/plot_power_sweep.py` |
| TA1 – Normal operation | Records the CAN traffic between battery and inverter together with the Modbus values | `TA_can_recording/ta_capture.py <INVERTER_IP> --label TA1_normal` | `TA_can_recording/ta_analyse.py <run folder>` |
| TA2 – Battery start-up | Battery switched on from the off state; timed recording | `TA_can_recording/run_ta2_battery_startup.sh` | runs `ta_analyse.py` automatically |
| TA3 – CAN failure | BMS cable unplugged during operation while the DC connection stays; timed recording | `TA_can_recording/run_ta3_can_failure.sh` | runs `ta_analyse.py` automatically |

Shared modules in `common/`:

- `mb.py` – Modbus TCP client (standard library only) with the register table used in the tests.
  Every read and write is logged automatically to `<test folder>/logs/<run>/modbus_raw.csv`.
- `foxess_protocol.py` – decoder for the recorded BMS CAN frames (decoding only, it never sends).
- `can_up.sh` – brings the CAN adapter up in listen-only mode (receive only).

`analysis/rawlog.py` loads the run folders for the two evaluation scripts in `analysis/`.

## Requirements

- Python 3.7 or newer
- `python-can` for the TA tests, `matplotlib` for the figures (`pip install -r requirements.txt`)
- For the TA tests: Linux with SocketCAN and a CAN adapter (an Innomaker USB2CAN-C was used), 500 kbit/s

## Usage

- Give the IP address of the inverter as the first argument of every test script, for example
  `python3 T12_register_map/t12_register_map.py 192.0.2.10`, or replace the placeholder `INVERTER_IP`
  in `common/mb.py`, `TA_can_recording/ta_capture.py` and the two `run_ta*.sh` scripts.
- Keep the folder structure: the scripts find `common/` relative to their own folder.
- Each run creates its own folder under `logs/` next to the script (not part of this repository).

## Safety

T13 and T16 change the operating state of the inverter. They only write after `--arm` is given,
and they restore the original settings at the end, also after Ctrl-C. T12 and the TA tests are
read-only: Modbus is only read, and the CAN adapter is used in listen-only mode, so nothing is sent
to the battery or the inverter. Use the scripts only on an installation you are responsible for.

## Notes

- Register addresses follow the FoxESS Modbus Protocol V1.05.04.00. They were not all verified on
  the Solarwatt firmware; checking this was part of the tests.
- The CAN frame layout in `foxess_protocol.py` follows the community description in
  [Battery-Emulator](https://github.com/dalathegreat/Battery-Emulator) (GPL-3.0) and
  [FoxESS-Canbus-Protocol](https://github.com/FozzieUK/FoxESS-Canbus-Protocol). It is not a
  Solarwatt or FoxESS document.
- The measurement data are not included.
