# print_abort: interruptible cancel for Klipper

A Klipper extension that makes the **Cancel** button work *right away*, even
while a long macro, a heat-up wait or a homing move is running.

In stock Klipper a cancel request waits until the current command has
finished. If you cancel just after starting a print, you have to wait for the
whole `PRINT_START` (heating, homing, QGL, wiping, ...) before anything
happens. The usual workaround is an emergency stop and a firmware restart.

With `print_abort`, the running command is interrupted within about 0–1 s.
The nozzle is lifted a few millimetres and your normal `CANCEL_PRINT` runs.

> [!WARNING]
> **This code was generated with AI (Claude, by Anthropic)** and reviewed and
> tested by a human. It has been tested on some configurations but not all:
> see [Tested](#tested). It hooks into internal Klipper functions, so a
> Klipper update can break it. Test it carefully on your own printer, with a
> hand near the power switch, before relying on it. Use at your own risk.

> [!IMPORTANT]
> **Using version 1.0.0? Please update.** It breaks manual calibration
> (`PROBE_CALIBRATE`, `CARTOGRAPHER_SCAN_CALIBRATE`, ...) with
> `gcode command ABORT already registered`. In 1.1.0 the `ABORT` command is
> renamed to `PRINT_ABORT`. See the [changelog](CHANGELOG.md).

---

## Features

- **Interrupts macros**: the abort is checked before every line of every
  macro, including nested ones.
- **Interrupts heater waits**: `M109`, `M190` and `TEMPERATURE_WAIT`. The
  check runs once per second.
- **Interrupts homing and probing moves**: `G28`, `PROBE`, the probing moves of
  `QUAD_GANTRY_LEVEL` / `Z_TILT_ADJUST`, and `CARTOGRAPHER_TOUCH`. The move is
  stopped the same way an endstop trigger stops it, about 50 ms after the
  request.
- **Lifts the nozzle**: runs a configurable `abort_gcode` (default: Z +5 mm)
  and then your usual `CANCEL_PRINT`.
- **Critical sections**: `ABORT_DISABLE` / `ABORT_ENABLE`, like `cli`/`sei` on
  a microcontroller, protect parts of a macro that must not be stopped
  halfway. A cancel requested inside a section is held and fires right after
  it.
- **Clean job state**: a print started from a file ends as **cancelled**, not
  as an error.
- **No change when idle**: if nothing long is running, cancel behaves exactly
  as before. Pause and resume are not touched.

## Requirements

- Klipper (tested on master, December 2026)
- A `[pause_resume]` section (already present in the Mainsail and Fluidd
  configs)
- Moonraker with Mainsail or Fluidd for the Cancel button. Typing
  `CANCEL_PRINT` in the console works too.

## Installation

```bash
cd ~
git clone https://github.com/<your-user>/klipper-print-abort.git
ln -sf ~/klipper-print-abort/print_abort.py ~/klipper/klippy/extras/print_abort.py
# keep the Klipper repo clean for Moonraker's update manager
echo "klippy/extras/print_abort.py" >> ~/klipper/.git/info/exclude
```

Add this to `printer.cfg`:

```ini
[print_abort]
```

Then **restart the Klipper service**:

```bash
sudo systemctl restart klipper
```

> [!IMPORTANT]
> `RESTART`, `FIRMWARE_RESTART` and Mainsail's "Save & Restart" only reload
> the config, not the Python code. After installing or updating
> `print_abort.py`, always restart the service. Otherwise Klipper keeps the
> old version, and newer options are reported as
> `Option '...' is not valid in section 'print_abort'`.

If you run a fork such as Kalico, or a non-default install path, put the file
in the `klippy/extras/` folder of the Klipper that actually runs:
`systemctl cat klipper | grep ExecStart` shows which one that is.

### Updating

```bash
cd ~/klipper-print-abort && git pull
sudo systemctl restart klipper
```

Check the [changelog](CHANGELOG.md) for breaking changes.

### Optional: updates through Moonraker

Add this to `moonraker.conf`:

```ini
[update_manager print_abort]
type: git_repo
path: ~/klipper-print-abort
origin: https://github.com/<your-user>/klipper-print-abort.git
primary_branch: main
managed_services: klipper
is_system_service: False
```

## Configuration

All options are optional:

```ini
[print_abort]
#verbose: True
#   Print "interrupted after x.xs" in the console.
#motors_off_on_homing_abort: True
#   After an aborted homing, Klipper's normal reaction to a failed G28 is to
#   switch all motors off and mark every axis unhomed. Set this to False to
#   keep the motors powered (axes are still marked unhomed).
#abort_gcode:
#   G-code run right after the interruption, before CANCEL_PRINT.
#   The default lifts Z by 5 mm (clamped to Z max) if Z is homed:
#     {% set th = printer.toolhead %}
#     {% if 'z' in th.homed_axes %}
#       {% set z = printer.gcode_move.gcode_position.z %}
#       {% set zmax = th.axis_maximum.z - printer.gcode_move.homing_origin.z %}
#       SAVE_GCODE_STATE NAME=_print_abort
#       G90
#       G1 Z{[z + 5, zmax]|min} F900
#       RESTORE_GCODE_STATE NAME=_print_abort
#     {% endif %}
```

## Commands

| Command | Description |
|---|---|
| `ABORT_DISABLE` | Start a section that a cancel can't interrupt. Sections can be nested. |
| `ABORT_ENABLE` | End the section. A cancel requested during it fires on the next line. `FORCE=1` clears every nesting level. |
| `PRINT_ABORT` | Typed in the console while something runs: interrupts it and runs `abort_gcode`, without `CANCEL_PRINT`. When idle, it just runs `abort_gcode`. |

Plain `ABORT` belongs to Klipper: it cancels a manual calibration. Up to
version 1.0.0 this extension used that name, which made those calibrations
crash.

Status variables for macros: `printer.print_abort.disable_depth` and
`printer.print_abort.abort_pending`.

### Critical section example

```ini
[gcode_macro PRINT_START]
gcode:
    G28                     # can be cancelled
    ABORT_DISABLE
    NOZZLE_WIPE_PASS        # nozzle pushed into the plate: never stop halfway
    ABORT_ENABLE            # a pending cancel fires here, after the lift
    CARTOGRAPHER_TOUCH      # can be cancelled again
```

The nesting depth resets to 0 whenever a top-level command ends, normally or
with an error. A macro can't leave aborts disabled by mistake. The flip side:
a section can't span several lines of a sliced G-code file; it has to be
inside one macro call.

## How it works

Klipper processes one G-code command at a time while holding an internal
lock. A macro counts as one command. A cancel request from the API has to wait
for that lock, so it only runs once the macro has finished.

`print_abort` sits in front of the cancel request (Moonraker's
`pause_resume/cancel` endpoint, and `CANCEL_PRINT` / `PRINT_ABORT` sent through
`gcode/script`):

1. If the lock is free (nothing long running), the request is passed on
   unchanged.
2. If the lock is held, it sets an *abort pending* flag and waits for the lock.
3. The running command sees the flag at the next check point and unwinds with
   an error:
   - before each macro line;
   - in each iteration of the heater wait loops;
   - in the drip loop of homing and probing moves. Klipper streams these moves
     in ~50 ms slices and stops when the endstop fires; the abort is treated
     as one more reason to stop.
4. The error is caught at the top level, so the print isn't marked as failed.
   While still holding the lock, `abort_gcode` runs, then `CANCEL_PRINT`.
   Nothing else can run in between.

## Limitations

- **Moves already queued still run.** Ordinary moves already in Klipper's
  look-ahead queue (up to about 2 s of motion) complete before the lift.
- **Not interruptible:** built-in commands made of ordinary moves rather than
  probing moves, such as a Cartographer **scan-mode `BED_MESH_CALIBRATE`**,
  or a long `G4` dwell.
- **After an aborted homing,** the axes are unhomed (and by default the motors
  are off), so the Z lift is skipped. On a Voron 2.4 the gantry can sag
  slightly when the motors are released.
- **Internal hooks.** It relies on private Klipper internals
  (`GCodeDispatch._process_commands`, the heater wait loop,
  `toolhead.drip_move`, the webhook endpoint table). A Klipper update can
  break it. After each update, cancel once during a heat-up and once during
  homing to check it still works.
- **Serial clients.** Only Moonraker clients (Mainsail, Fluidd, KlipperScreen,
  Moonraker's API) and the console are intercepted. OctoPrint over the serial
  port isn't covered.

## Tested

Tested with Klipper master in a simulated Klipper environment: real Klipper
code in batch mode, with no real printer attached.

Checked for 1.1.0 (December 2026):

| Scenario | Result |
|---|---|
| `MANUAL_PROBE`, `Z_ENDSTOP_CALIBRATE` with `TESTZ` / `ACCEPT` / `ABORT` | Work normally (1.0.0 crashed Klipper on `MANUAL_PROBE`) |
| Cancel after a finished manual calibration | Still interrupts a running macro |
| Nested macros, from the console and from a printed file | Interrupted in ~10 ms, printed file ends as **cancelled** |
| `PRINT_ABORT` during a macro and when idle | Interrupts and lifts Z / only lifts Z, no `CANCEL_PRINT` |
| `ABORT_DISABLE` section | Cancel deferred to the end of the section |
| `M109` / `TEMPERATURE_WAIT` | Interrupted within 1 s |
| `G28 Z` (15 s move), cancel after 2 s | Stopped after 2.00 s |
| `G28` inside a print from a file | Stopped, job **cancelled** |

Checked for 1.0.0 (November 2026), not repeated for 1.1.0:

| Scenario | Result |
|---|---|
| `PROBE` from Z=40, cancel after 1.5 s | Stopped at Z 32.5, position kept, Z lifted to 37.5 |
| Homing inside an `ABORT_DISABLE` section | Cancel deferred to the end of the section |
| `motors_off_on_homing_abort: False` | Motors kept on, re-homing and cancelling again works |
| Double click on Cancel | Second click just runs `CANCEL_PRINT` again, harmless |

It has been used on some real printer configurations, but **not all
configurations, kinematics, probes and forks have been tested.** In
particular, Cartographer's own retry logic during `CARTOGRAPHER_TOUCH`, other
probe plugins (Beacon, Eddy, Klicky, ...), multi-MCU setups and Kalico were
not tested. Feedback and issue reports are welcome.

## Credits and license

- Code generated with **Claude (Anthropic)** in collaboration with the
  repository author, who tested and maintains it.
- Parts of the heater wait loops are adapted from Klipper's
  `klippy/extras/heaters.py`.
- Licensed under the **GNU GPLv3**, the same licence as Klipper.
