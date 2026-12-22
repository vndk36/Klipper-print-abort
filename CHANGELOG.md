# Changelog

## 1.1.0 - 2026-12-22

### Fixed

- **Manual calibration crashed Klipper.** `print_abort` permanently registered
  a command named `ABORT`. Klipper needs that name for the Accept/Abort step
  of its manual probe tool, so starting a manual calibration shut the printer
  down with `Internal error on command:"..."`, and `klippy.log` showed
  `gcode command ABORT already registered`.
  Seen with `CARTOGRAPHER_SCAN_CALIBRATE`. It affects every command that uses
  Klipper's manual probe tool, such as `PROBE_CALIBRATE`,
  `Z_ENDSTOP_CALIBRATE` and `MANUAL_PROBE`, and other tools that register
  their own `ABORT`, such as `BED_SCREWS_ADJUST`.

### Changed

- **Breaking:** the `ABORT` command is now called `PRINT_ABORT`. `ABORT` is
  left to Klipper.

The Cancel button, `CANCEL_PRINT`, `ABORT_DISABLE`, `ABORT_ENABLE` and all
config options are unchanged.

### Upgrading from 1.0.0

1. Replace `print_abort.py` (or run `git pull` in the repository folder).
2. If a macro or button calls plain `ABORT` to use this extension, change it to
   `PRINT_ABORT`.
3. Restart the Klipper **service**. `RESTART` and `FIRMWARE_RESTART` don't
   reload Python code:

   ```bash
   sudo systemctl restart klipper
   ```

## 1.0.0 - 2026-11-24

First version.

- Cancel interrupts macros, heater waits (`M109`, `M190`, `TEMPERATURE_WAIT`)
  and homing/probing moves.
- Configurable `abort_gcode`, which lifts Z by 5 mm by default.
- `ABORT_DISABLE` / `ABORT_ENABLE` critical sections.
- `motors_off_on_homing_abort` option.
