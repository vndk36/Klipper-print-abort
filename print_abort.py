# Abort long-running G-code (macros, heater waits) on a cancel request
#
# Drop into ~/klipper/klippy/extras/ and add [print_abort] to printer.cfg.
#
# Normally Klipper runs one G-code command at a time, so a cancel coming
# from Mainsail/Fluidd/Moonraker waits until a running macro (PRINT_START,
# a nozzle wipe, ...) or a M109/M190/TEMPERATURE_WAIT finishes.
#
# This module intercepts the cancel request (pause_resume/cancel endpoint
# used by the UI cancel button, and CANCEL_PRINT / PRINT_ABORT typed in
# the console) while another command holds the G-code mutex. It sets a flag
# that is checked:
#   - before every line of every macro / script
#   - every second inside M109 / M190 / M104 S.. with wait / TEMPERATURE_WAIT
#   - every ~50 ms during homing and probing moves (G28, PROBE, QGL/Z_TILT
#     probing, CARTOGRAPHER_TOUCH, ...): the move is stopped the same way an
#     endstop trigger stops it, and the command fails with an abort error
# The running command is unwound with an error, then (still holding the
# G-code lock so nothing else can sneak in) `abort_gcode` runs (default:
# lift Z a bit) followed by the original request (your CANCEL_PRINT).
#
# Critical sections (like cli/sei on a microcontroller):
#   ABORT_DISABLE      ; nestable, depth counter
#   ...                ; an abort requested here is held (latched)...
#   ABORT_ENABLE       ; ...and fires on the first line after this
# The depth is reset to 0 whenever a top-level command ends (normally or
# with an error), so a macro can never leave aborts disabled; a section
# therefore can't span several lines of a sliced G-code file.
# Status: printer.print_abort.disable_depth / .abort_pending
#
# After an aborted homing Klipper switches all motors off and marks every
# axis unhomed (its normal reaction to a failed G28). With
#   motors_off_on_homing_abort: False
# the motors stay powered (axes are still marked unhomed).
#
# Not interruptible: built-in commands made of ordinary moves, such as a
# scan-mode BED_MESH_CALIBRATE, or a long G4 dwell. Ordinary moves already in
# the look-ahead queue (up to ~2 s of motion) still complete.
#
# The command is named PRINT_ABORT, not ABORT: Klipper registers its own
# temporary ABORT command during manual probing (PROBE_CALIBRATE,
# CARTOGRAPHER_SCAN_CALIBRATE, ...) and shuts down if the name is taken.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import logging


class PrintAbort:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object('gcode')
        gcode_macro = self.printer.load_object(config, 'gcode_macro')
        self.abort_template = gcode_macro.load_template(
            config, 'abort_gcode', DEFAULT_ABORT_GCODE)
        self.verbose = config.getboolean('verbose', True)
        self.motors_off_on_homing_abort = config.getboolean(
            'motors_off_on_homing_abort', True)
        self.mutex = self.gcode.get_mutex()
        self.abort_pending = False
        self.in_abort = False
        self.request_time = 0.
        self.disable_depth = 0
        self.deferred_noted = False
        # set when a homing/probing move was aborted; every further
        # homing/probing move of the same command is refused and the
        # resulting error is treated as an abort at the top level
        self.motion_aborted = False

        # AbortError is a normal G-code error, so every macro level unwinds
        class AbortError(self.gcode.error):
            pass
        self.AbortError = AbortError

        # 1) check the flag before every G-code line
        self._orig_process_commands = self.gcode._process_commands
        self.gcode._process_commands = self._process_commands
        # 2) swallow the abort error at the top level (virtual_sdcard,
        #    webhooks) so the print is not flagged as an "error" and the
        #    regular CANCEL_PRINT path decides the final state
        self._orig_run_script = self.gcode.run_script
        self.gcode.run_script = self._run_script

        # Never register plain 'ABORT' here, see the note at the top
        self.gcode.register_command('PRINT_ABORT', self.cmd_PRINT_ABORT,
                                    desc=self.cmd_PRINT_ABORT_help)
        self.gcode.register_command('ABORT_DISABLE', self.cmd_ABORT_DISABLE,
                                    desc=self.cmd_ABORT_DISABLE_help)
        self.gcode.register_command('ABORT_ENABLE', self.cmd_ABORT_ENABLE,
                                    desc=self.cmd_ABORT_ENABLE_help)
        self.printer.register_event_handler('klippy:connect',
                                            self._handle_connect)

    def _handle_connect(self):
        # 3) interruptible heater waits
        pheaters = self.printer.lookup_object('heaters')
        self.pheaters = pheaters
        pheaters._wait_for_temperature = self._wait_for_temperature
        mux = self.gcode.mux_commands.get('TEMPERATURE_WAIT')
        if mux is not None:
            key, values = mux
            for name in list(values.keys()):
                values[name] = self.cmd_TEMPERATURE_WAIT
        # 4) interruptible homing / probing moves
        self.toolhead = self.printer.lookup_object('toolhead')
        self._orig_drip_move = self.toolhead.drip_move
        self.toolhead.drip_move = self._drip_move
        stepper_enable = self.printer.lookup_object('stepper_enable', None)
        if stepper_enable is not None and not self.motors_off_on_homing_abort:
            self._orig_motor_off = stepper_enable.motor_off
            stepper_enable.motor_off = self._motor_off
        # 5) intercept cancel requests coming from the API
        webhooks = self.printer.lookup_object('webhooks')
        eps = webhooks._endpoints
        if 'pause_resume/cancel' in eps:
            eps['pause_resume/cancel'] = self._wrap_endpoint(
                eps['pause_resume/cancel'], lambda wr: True)
        else:
            logging.warning("print_abort: no [pause_resume] section, the "
                            "UI cancel button can't be intercepted")
        eps['gcode/script'] = self._wrap_endpoint(
            eps['gcode/script'], self._is_cancel_script)

    # ------------------------------------------------------------------
    def _is_cancel_script(self, web_request):
        try:
            script = web_request.get_str('script')
        except Exception:
            return False
        cmd = script.strip().split('\n')[0].strip().upper()
        return cmd.startswith('CANCEL_PRINT') or cmd == 'PRINT_ABORT'

    def _wrap_endpoint(self, orig_cb, is_cancel):
        def wrapper(web_request):
            if (not is_cancel(web_request) or self.in_abort
                    or not self.mutex.test()):
                # Nothing blocking (or not a cancel) - normal behaviour
                orig_cb(web_request)
                return
            # Something is running: ask it to bail out, then take the lock
            self.request_time = self.reactor.monotonic()
            self.abort_pending = True
            self.gcode.respond_info("print_abort: abort requested, "
                                    "interrupting current command")
            with self.mutex:
                self.abort_pending = False
                self.deferred_noted = False
                self.motion_aborted = False
                self.in_abort = True
                try:
                    if self.verbose:
                        dt = self.reactor.monotonic() - self.request_time
                        self.gcode.respond_info(
                            "print_abort: command interrupted after %.1fs"
                            % (dt,))
                    self._run_abort_gcode()
                    # Run the original request (eg CANCEL_PRINT) while we
                    # still hold the lock. The endpoint itself would call
                    # run_script() and dead-lock on the mutex, so run the
                    # equivalent script directly.
                    self._run_original(web_request)
                finally:
                    self.in_abort = False
        return wrapper

    def _run_original(self, web_request):
        method = web_request.get_method()
        if method == 'gcode/script':
            script = web_request.get_str('script')
        else:
            script = 'CANCEL_PRINT'
        if script.strip().upper() == 'PRINT_ABORT':
            return  # abort_gcode already ran
        self._orig_process_commands(script.split('\n'), need_ack=False)

    def _run_abort_gcode(self):
        try:
            script = self.abort_template.render()
            self._orig_process_commands(script.split('\n'), need_ack=False)
        except self.gcode.error as e:
            logging.exception("print_abort: abort_gcode failed")
            self.gcode.respond_info("print_abort: abort_gcode failed: %s"
                                    % (str(e),))

    def _abort_due(self):
        if not self.abort_pending or self.in_abort:
            return False
        if self.disable_depth > 0:
            if not self.deferred_noted:
                self.deferred_noted = True
                self.gcode.respond_info("print_abort: in ABORT_DISABLE "
                                        "section, abort deferred")
            return False
        self.abort_pending = False
        return True

    def _check_abort(self):
        if self._abort_due():
            raise self.AbortError("Aborted by user")

    # ------------------------------------------------------------------
    def _process_commands(self, commands, need_ack=True):
        orig = self._orig_process_commands
        try:
            for line in commands:
                if need_ack and self._abort_due():
                    # Top level of a serial/tty client: errors must not
                    # escape
                    self.gcode._respond_error("Aborted by user")
                    return
                self._check_abort()
                orig([line], need_ack)
        finally:
            if need_ack:
                # end of a top-level command from a serial/tty client
                self.disable_depth = 0
                self.motion_aborted = False

    def _run_script(self, script):
        try:
            self._orig_run_script(script)
        except self.AbortError:
            logging.info("print_abort: script aborted")
        except self.gcode.error as e:
            if not self.motion_aborted:
                raise
            # eg "Error during homing move: Aborted by user"
            logging.info("print_abort: script aborted (%s)", str(e))
        finally:
            # end of a top-level command: never leave aborts disabled
            self.disable_depth = 0
            self.motion_aborted = False

    # ------------------------------------------------------------------
    # Homing / probing moves are "drip" moves: the host streams them in
    # ~50 ms slices and stops when the endstop completion fires. Wrapping
    # that completion lets an abort stop the move exactly like a trigger.
    def _drip_move(self, newpos, speed, drip_completion):
        if self.motion_aborted:
            raise self.AbortError("Aborted by user")
        proxy = _AbortableCompletion(self, drip_completion)
        self._orig_drip_move(newpos, speed, proxy)
        if proxy.aborted:
            # homing_move() turns this into "Error during homing move: ..."
            # after it has cleanly stopped the endstop
            raise self.AbortError("Aborted by user")

    def _motor_off(self):
        if not self.motion_aborted:
            self._orig_motor_off()
            return
        # failed G28 because of an abort: keep motors powered, only drop
        # the homed state (the position is no longer trustworthy)
        self.toolhead.get_kinematics().clear_homing_state("xyz")
        self.gcode.respond_info("print_abort: homing aborted, motors kept "
                                "enabled, axes unhomed")

    # ------------------------------------------------------------------
    # Copies of klippy/extras/heaters.py wait loops with an abort check
    def _wait_for_temperature(self, heater):
        if self.printer.get_start_args().get('debugoutput') is not None:
            return
        toolhead = self.printer.lookup_object("toolhead")
        eventtime = self.reactor.monotonic()
        while not self.printer.is_shutdown() and heater.check_busy(eventtime):
            self._check_abort()
            print_time = toolhead.get_last_move_time()
            self.gcode.respond_raw(self.pheaters._get_temp(eventtime))
            eventtime = self.reactor.pause(eventtime + 1.)
        self._check_abort()

    def cmd_TEMPERATURE_WAIT(self, gcmd):
        sensor_name = gcmd.get('SENSOR')
        min_temp = gcmd.get_float('MINIMUM', float('-inf'))
        max_temp = gcmd.get_float('MAXIMUM', float('inf'), above=min_temp)
        if min_temp == float('-inf') and max_temp == float('inf'):
            raise gcmd.error(
                "Error on 'TEMPERATURE_WAIT': missing MINIMUM or MAXIMUM.")
        if self.printer.get_start_args().get('debugoutput') is not None:
            return
        if sensor_name in self.pheaters.heaters:
            sensor = self.pheaters.heaters[sensor_name]
        else:
            sensor = self.printer.lookup_object(sensor_name)
        toolhead = self.printer.lookup_object("toolhead")
        eventtime = self.reactor.monotonic()
        while not self.printer.is_shutdown():
            self._check_abort()
            temp, target = sensor.get_temp(eventtime)
            if temp >= min_temp and temp <= max_temp:
                return
            print_time = toolhead.get_last_move_time()
            gcmd.respond_raw(self.pheaters._get_temp(eventtime))
            eventtime = self.reactor.pause(eventtime + 1.)

    cmd_PRINT_ABORT_help = ("Lift the nozzle (abort_gcode). Sent from the "
                            "console while a command is running, interrupts "
                            "it first")
    def cmd_PRINT_ABORT(self, gcmd):
        self._run_abort_gcode()

    cmd_ABORT_DISABLE_help = ("Start a section that a cancel request can't "
                              "interrupt (nestable)")
    def cmd_ABORT_DISABLE(self, gcmd):
        self.disable_depth += 1

    cmd_ABORT_ENABLE_help = ("End an ABORT_DISABLE section; a cancel "
                             "requested meanwhile fires right after")
    def cmd_ABORT_ENABLE(self, gcmd):
        if gcmd.get_int('FORCE', 0):
            self.disable_depth = 0
        elif self.disable_depth > 0:
            self.disable_depth -= 1
        if self.disable_depth == 0:
            self.deferred_noted = False

    def get_status(self, eventtime):
        return {'disable_depth': self.disable_depth,
                'abort_pending': self.abort_pending}


class _AbortableCompletion:
    # Stands in for the endstop completion given to toolhead.drip_move().
    # motion_queuing.drip_update_time() only calls test() and wait().
    POLL = 0.050

    def __init__(self, pa, completion):
        self.pa = pa
        self.completion = completion
        self.aborted = False

    def test(self):
        if self.completion.test():
            return True
        if not self.aborted and self.pa._abort_due():
            self.aborted = True
            self.pa.motion_aborted = True
        return self.aborted

    def wait(self, waketime=None, waketime_result=None):
        if self.test():
            if self.completion.test():
                return self.completion.result
            return 1
        limit = self.pa.reactor.monotonic() + self.POLL
        if waketime is None or waketime > limit:
            waketime = limit
        return self.completion.wait(waketime, waketime_result)


DEFAULT_ABORT_GCODE = """
{% set th = printer.toolhead %}
{% if 'z' in th.homed_axes %}
  {% set z = printer.gcode_move.gcode_position.z %}
  {% set zmax = th.axis_maximum.z - printer.gcode_move.homing_origin.z %}
  SAVE_GCODE_STATE NAME=_print_abort
  G90
  G1 Z{[z + 5, zmax]|min} F900
  RESTORE_GCODE_STATE NAME=_print_abort
{% endif %}
"""


def load_config(config):
    return PrintAbort(config)
