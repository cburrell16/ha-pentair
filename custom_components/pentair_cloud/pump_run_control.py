"""Start or stop a pump program: read, write ``c1``, then wait for the device to confirm.

See the `pump_run` module for the command and what confirms it. Commands for
a device's programs run one at a time, as they all write the same command
field. As for the relay, a started command runs on in its own task even if
its caller is cancelled.

What is remembered between commands:

* The last command sent that no device report has confirmed. It may still
  arrive, so a program whose own start is unconfirmed is stopped even if it
  reads idle. As for the relay, a later command that is confirmed clears it:
  it is assumed that the device acts on commands in the order sent, so one
  can't arrive after a later one it has acted on.
* That a stop was sent and the pump has not been seen enabled since, and when
  the enable that follows is due: at once, once no schedule window is open,
  or after a hold. A poll sends it once due, so a stop that timed out, or an
  enable that failed, is put right without another command.
* When a stop last turned the heater off, so a later stop waits for the
  cool-down to show.
* A stop asked for with the heater on, which waits for the heater's
  cool-down and is sent by a poll once it is over (`_pending_check`).

The owed enable, the heater-off time and a waiting stop (what it is to do,
when it was asked for and for which program) are saved, and kept across a
restart; the rest is lost then, the watch a waiting stop keeps included,
so its wait starts again.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime
import logging
import time
from typing import TYPE_CHECKING, Any, Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN
from .field_control import FieldState, FieldWrite, async_set_field
from .pump import MAX_RPM, MIN_RPM, PUMP_PROGRAMS, requested_rpm, speed
from .pump_control import DATA_PROGRAMS, async_set_program_speed
from .pump_run import (
    COMMAND,
    ENABLE,
    HEATER,
    STOP,
    RunProgram,
    cool_down_left,
    enable_blocker,
    enabled,
    heater_mode,
    heater_on,
    is_running,
    manual_program,
    overridden,
    priming,
    pump_enabled,
    rpm_zero,
    running_program,
    scheduled_run,
    schedules_clear_at,
    shown_menu,
    shows,
    start_blocker,
    started,
    stop_blocker,
    stopped,
    turning,
)
from .relay import (
    VERIFY_INTERVAL,
    VERIFY_TIMEOUT,
    last_report,
    report_blocker,
    reported_after,
)
from .relay_control import (
    _async_read,
    _async_write,
    _is_current,
    _now_ms,
    _WriteNotApplied,
)

if TYPE_CHECKING:
    from .coordinator import PentairDeviceDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

# A command that no report has shown this long after it was sent is taken as
# dropped. The device reports every half minute or so, so this is some 30
# reports. Without it a stop the device never got would keep its enable owed
# forever, and that enable could undo a disable later made in the app.
UNCONFIRMED_EXPIRY: Final = 15 * 60

# What follows a stop: the enable sent at once, so the schedules run on; held
# until no schedule window is open, for a stop during a scheduled run; or
# held for `HOLD`, for the pump turned off on purpose
ENABLE_NOW: Final = "now"
ENABLE_AFTER_SCHEDULE: Final = "schedule"
ENABLE_AFTER_HOLD: Final = "hold"
# How long the pump stays disabled when turned off, or disabled outside Home
# Assistant, before Home Assistant enables it again: long enough for a
# maintenance job, short enough that a forgotten pump isn't off for a day.
# Turning it off again starts the hold again.
HOLD: Final = 4 * 3600
# What a hold is for, as the held-until sensor reports it: the pump turned off
# (in Home Assistant or the app), or a stop during a scheduled run, held until
# the windows close. Alerts about a pump left off want only the first.
HOLD_PUMP_OFF: Final = "pump_off"
HOLD_SCHEDULE: Final = "schedule"
# The longest a stop in a program's own schedule window is held, for windows
# that cover the whole day. Not `HOLD`: a window can be longer than that
# (six hours, say), and ending the hold inside it would let the schedule
# start the pump again
WINDOW_HOLD_MAX: Final = 24 * 3600
# An enable Home Assistant sends itself that Pentair refused is tried again
# this long after
ENABLE_RETRY: Final = 5 * 60
# After Home Assistant turns the heater off for a stop, a stop with the
# heater reading off is refused until a report this much newer: the write may not have reached the heater,
# and the cool-down count may not have started in the first reports
HEATER_OFF_SETTLE: Final = 2 * 60
# The wait ends this long after the heater-off by Home Assistant's clock in
# any case, so a clock that jumps can't refuse stops for longer; the
# cool-down count still refuses one while it runs
HEATER_OFF_SETTLE_MAX: Final = 10 * 60
# A stop asked for with the heater on waits at least this long after the
# heater-off was confirmed, by Home Assistant's clock, before it is sent.
# About the cool-down an IntelliConnect's heater was seen to run (2026-12-24)
HEATER_COOL_MIN: Final = 5 * 60
# Two trusted reports further apart than this, by Pentair's clock, leave a
# time the heater was not watched: it may have run, so the wait starts again
HEATER_WATCH_GAP: Final = 3 * 60
# A waiting stop not sent this long after it was asked for is dropped, and
# the pump left running, which is the safe side for the heater
HEATER_STOP_GIVE_UP: Final = 30 * 60
# After Home Assistant turns the heater off, how long a stop that is not
# the one waiting for the cool-down is refused, and speed writes with it:
# the time a heater-off that was not confirmed may still take to apply,
# then the minimum wait. Counted from the confirmation when there was one
HEATER_COOL_WINDOW: Final = int(VERIFY_TIMEOUT) + HEATER_COOL_MIN
# Why a waiting stop is sent: the cool-down is over
PENDING_COOLED: Final = "cooled"


@dataclass
class RunState:
    """What is remembered about a device's program commands between commands.

    Kept for as long as Home Assistant runs, for the reasons given on
    `relay_control.RelayState`. What `async_load_states` names is saved
    and kept across a restart; the rest is lost then.
    """

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # The ``c1`` value of the last sent command no device report has confirmed
    unconfirmed: str | None = None
    # The device's last report when that command returned, if it was read
    unconfirmed_since: int | None = None
    # When that command was sent, by Home Assistant's clock
    unconfirmed_written: int | None = None
    # A stop was sent and the pump has not been seen enabled since
    owes_enable: bool = False
    # Only a report newer than this, in epoch ms, shows the pump enabled
    # since: the stop's write by Home Assistant's clock, then the report that
    # confirmed the stop, by the command or later by a poll. An older report
    # read later says nothing.
    owes_after: int | None = None
    # When Home Assistant sends the owed enable itself, in epoch ms by its own
    # clock: once every schedule window around a stopped scheduled run has
    # closed. None means due at once.
    enable_at: int | None = None
    # When the pump was last held off, in epoch ms by Home Assistant's clock
    held_since: int | None = None
    # What the hold is for, `HOLD_PUMP_OFF` or `HOLD_SCHEDULE`; read only
    # while held_since is set
    hold: str | None = None
    # A command started from a poll is on its way, so polls start no other
    starting: bool = False
    # An enable a poll sent that failed is tried again after this
    poll_after: int = 0
    # The same for a stop that waited for the heater's cool-down, kept
    # apart: a refused stop must not put off an enable the heater needs
    stop_after: int = 0
    # When Home Assistant last wrote the heater off for a stop, in epoch ms:
    # set before the write, and moved to the confirmation when there is
    # one. Cleared once a stop that waited out the cool-down is sent
    heater_off_at: int | None = None
    # The device's last report then, by Pentair's clock, and the first
    # report seen newer than it, the first made after the write: the wait
    # after the heater-off is counted from that one, on Pentair's clock, as
    # the two clocks may differ and the last report may be minutes old
    heater_off_report: int | None = None
    heater_off_seen: int | None = None
    # The heater's mode, as written to turn it off for a stop
    heater: FieldState = field(default_factory=FieldState)
    # A stop asked for while the heater was on, waiting for its cool-down:
    # the intent it is sent with (`ENABLE_NOW`, `ENABLE_AFTER_SCHEDULE` or
    # `ENABLE_AFTER_HOLD`), or None. Saved, with the next two.
    pending_stop: str | None = None
    # When it was asked for, in epoch ms by Home Assistant's clock
    pending_asked: int | None = None
    # The program a program's stop was asked for: the stop is for its run
    # only. None for a pump-off, which stops whatever runs. Saved
    pending_program: int | None = None
    # When the wait counts from, by Home Assistant's clock: the heater-off's
    # confirmation, or the first report after a time the heater went unwatched
    heater_cool_from: int | None = None
    # The last trusted report seen while it waits, by Pentair's clock, and
    # the cool-down count it read. Not saved: a restart is itself a gap
    pending_report: int | None = None
    pending_count: int | None = None
    # The report the wait counts from, by Pentair's clock: the wait must
    # pass on both clocks, so neither one jumping ahead shortens it
    cool_report: int | None = None
    # A report that was older than the one seen before it: it restarts the
    # wait and decides nothing
    # The newest report seen for the waiting stop, by Pentair's clock (saved
    # with it): one older than this decides nothing
    pending_newest: int | None = None
    # What newer request the waiting stop is to be dropped for, at the next
    # trusted read (`_watch_pending`). It is never sent meanwhile, and is
    # saved with the stop
    superseded_by: str | None = None
    # When the watch a waiting stop kept of the heater last started again,
    # in epoch ms (saved): the window in which
    # other stops are refused counts from the later of this and
    # `heater_off_at` (`_heater_cooling`)
    cool_window_from: int | None = None
    # When a trusted read last showed the heater on, in epoch ms, whoever
    # turns it off after: the same window counts from it. Not saved (it
    # moves with every report while the heater runs), so not known across
    # a restart
    heater_seen_on: int | None = None
    # How many trusted reads have shown the heater on (a count, so no
    # clock is compared), and the count when the waiting stop was queued:
    # more than that, the heater was read on since, by whatever read
    heater_on_reads: int = 0
    # The program last read as running, kept while an override (menu 9, as
    # when the heater fires) is shown in its place, so its switch still
    # reads on and can stop it. None once the pump shows anything else, and
    # after a restart until a program shows again. `program_report` is the
    # report it was last noted from: an older one says nothing new, and
    # what was known is dropped
    last_program: int | None = None
    program_report: int | None = None
    # The command being sent and waited on, if any. A start may take effect
    # before it is confirmed, so it counts like an unconfirmed one meanwhile
    sending: str | None = None
    pending_heater_mark: int = 0
    # When a report newer than the last was last seen, by Home Assistant's
    # clock: the same report read for too long is no watch either
    pending_seen: int | None = None
    # When a stop began to be sent, by Home Assistant's clock, until its
    # command ends. Saved: found after a restart, it says Home Assistant may
    # have stopped while sending it. Only ever a label, read by nothing that
    # decides a command or a hold.
    stop_started: int | None = None
    # The held_since of a hold that followed a stop Home Assistant may have
    # cut off, shown on the held-until sensor. Tied to that hold: a later
    # hold, or none, is not flagged.
    interrupted_hold: int | None = None
    # The owed fields as they were before a stop set its own, saved in their
    # place until the stop is confirmed or its command ends, so no save writes
    # an enable for a stop yet to confirm, whichever device's change made it.
    # Only that window: what a command's fresh reads settle is saved as is.
    settled: tuple | None = None

    def forget(self) -> None:
        """Forget an unconfirmed command."""
        self.unconfirmed = None
        self.unconfirmed_since = None
        self.unconfirmed_written = None


DATA_RUN: HassKey[dict[str, RunState]] = HassKey(f"{DOMAIN}_pump_run")
DATA_STORE: HassKey[Store[dict[str, Any]]] = HassKey(f"{DOMAIN}_pump_run_store")
DATA_LOAD: HassKey[asyncio.Task[None]] = HassKey(f"{DOMAIN}_pump_run_load")
STORE_VERSION: Final = 1


async def async_load_states(hass: HomeAssistant) -> None:
    """Load what an earlier run of Home Assistant saved, once per run.

    An owed enable, when Home Assistant sends it itself, and the last
    heater-off a stop wrote are saved, so a restart doesn't leave the pump
    disabled or let a stop through before the heater's cool-down shows. An unconfirmed
    command is not.

    Every entry set up meanwhile waits for the one load, so none shows its
    controls before what was saved is back.
    """
    if (loading := hass.data.get(DATA_LOAD)) is None:
        loading = hass.data[DATA_LOAD] = hass.async_create_task(
            _async_load_states(hass), f"{DOMAIN} load pump state"
        )
    try:
        await asyncio.shield(loading)
    except Exception:
        # Not cached: the next setup loads again
        if hass.data.get(DATA_LOAD) is loading:
            hass.data.pop(DATA_LOAD, None)
            hass.data.pop(DATA_STORE, None)
        raise


async def _async_load_states(hass: HomeAssistant) -> None:
    store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, f"{DOMAIN}.pump_run")
    hass.data[DATA_STORE] = store
    saved = await store.async_load()
    if not isinstance(saved, dict):
        return
    states = hass.data.setdefault(DATA_RUN, {})
    for device_id, item in saved.items():
        if not isinstance(device_id, str) or not isinstance(item, dict):
            continue
        state = states.setdefault(device_id, RunState())
        state.owes_enable = item.get("owes_enable") is True
        state.owes_after = _saved_int(item.get("owes_after"))
        state.enable_at = _saved_int(item.get("enable_at"))
        state.held_since = _saved_int(item.get("held_since"))
        # A hold saved before the kind was, or an unknown kind: not known
        hold = item.get("hold")
        state.hold = hold if hold in (HOLD_PUMP_OFF, HOLD_SCHEDULE) else None
        heater_off_at = _saved_int(item.get("heater_off_at"))
        # One later than now was saved with a clock running ahead (or this
        # clock now runs behind): taken as now, so the wait still applies
        # but can't refuse every stop until Pentair's clock catches up
        state.heater_off_at = (
            min(heater_off_at, _now_ms()) if heater_off_at is not None else None
        )
        cool_window_from = _saved_int(item.get("cool_window_from"))
        state.cool_window_from = (
            min(cool_window_from, _now_ms()) if cool_window_from is not None else None
        )
        state.heater_off_report = _saved_int(item.get("heater_off_report"))
        state.heater_off_seen = _saved_int(item.get("heater_off_seen"))
        stop_started = _saved_int(item.get("stop_started"))
        # One later than now was saved with a clock running ahead: taken as now
        state.stop_started = (
            min(stop_started, _now_ms()) if stop_started is not None else None
        )
        state.interrupted_hold = _saved_int(item.get("interrupted_hold"))
        pending = item.get("pending_stop")
        asked = _saved_int(item.get("pending_asked"))
        ran = _saved_int(item.get("pending_program"))
        if (
            pending in (ENABLE_NOW, ENABLE_AFTER_SCHEDULE, ENABLE_AFTER_HOLD)
            and asked is not None
            # A program's stop is for the run it was asked for
            and (pending == ENABLE_AFTER_HOLD or ran is not None)
        ):
            state.pending_stop = pending
            state.pending_program = None if pending == ENABLE_AFTER_HOLD else ran
            # One later than now was saved with a clock running ahead
            state.pending_asked = min(asked, _now_ms())
            # The time Home Assistant was not running is a gap in its watch
            # of the heater: the wait starts again at the first report
            state.heater_cool_from = None
            state.pending_report = None
            # The newest report seen before the restart: a cached report
            # read first after it is told from a current one by it
            state.pending_newest = _saved_int(item.get("pending_newest"))
            superseded = item.get("pending_superseded_by")
            state.superseded_by = (
                superseded if isinstance(superseded, str) and superseded else None
            )
            state.pending_count = None
            state.pending_seen = None
            state.cool_report = None


def _saved_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def run_state_signal(device_id: str) -> str:
    """Return the signal sent when a device's remembered state may have changed.

    Entities that show it (the held-until sensor) write their state again on
    it: a command changes the hold after its last refresh has notified them,
    and a poll sees a disable in the app after they have written.
    """
    return f"{DOMAIN}_pump_run_state_{device_id}"


@callback
def _async_notify(hass: HomeAssistant) -> None:
    for device_id in hass.data.get(DATA_RUN, {}):
        async_dispatcher_send(hass, run_state_signal(device_id))


def _owed(state: RunState) -> tuple:
    """Return the owed fields: what a command may change before it confirms."""
    return (
        state.owes_enable,
        state.owes_after,
        state.enable_at,
        state.held_since,
        state.hold,
        state.interrupted_hold,
    )


@callback
def _async_save(hass: HomeAssistant) -> None:
    """Save the states now, in a task. Commands are rare, so writes are too.

    Every change to what is remembered is saved, so this is also where the
    entities that show it are told.

    A command's state is saved once it ends, not before its write. If Home
    Assistant stops in the seconds between a stop going out and that save,
    a restart doesn't know the enable is owed: it reads the stopped pump as
    disabled in the app and holds it, which the held-until sensor shows,
    and Resume schedule ends. Saving before the write was tried: waiting on
    the save opened a window in which the pump, the heater, the schedule or
    a shutdown could change what the command had checked, each needing its
    own recheck, for a gap this rare and this visible.

    A stop's start is saved instead, without waiting, as `stop_started`, so
    such a hold can usually be flagged as interrupted. Best effort: an exit
    before that save is written leaves the hold unlabelled, as before.
    While any command stop is unconfirmed, its device's owed fields are
    saved as they were before it (`settled`): an enable for it is never on
    disk until then.
    """
    _async_notify(hass)
    if (store := hass.data.get(DATA_STORE)) is None:
        return

    def snapshot() -> dict[str, Any]:
        saved = {}
        for device_id, state in hass.data.get(DATA_RUN, {}).items():
            (
                owes_enable,
                owes_after,
                enable_at,
                held_since,
                hold,
                interrupted_hold,
            ) = state.settled if state.settled is not None else _owed(state)
            saved[device_id] = {
                "owes_enable": owes_enable,
                "owes_after": owes_after,
                "enable_at": enable_at,
                "held_since": held_since,
                "hold": hold,
                "interrupted_hold": interrupted_hold,
                "stop_started": state.stop_started,
                "heater_off_at": state.heater_off_at,
                "heater_off_report": state.heater_off_report,
                "heater_off_seen": state.heater_off_seen,
                "cool_window_from": state.cool_window_from,
                "pending_stop": state.pending_stop,
                # A newer request it is to be dropped for at the next
                # trusted read: kept with it, so that read is still
                # watched first after a restart
                "pending_superseded_by": state.superseded_by,
                "pending_asked": state.pending_asked,
                "pending_program": state.pending_program,
                "pending_newest": state.pending_newest,
            }
        return saved

    hass.async_create_background_task(
        store.async_save(snapshot()), f"{DOMAIN} save pump state"
    )


class _NotConfirmed(Exception):
    """A sent command was not confirmed. It may still apply."""

    def __init__(self, unclear: str | None) -> None:
        super().__init__(unclear)
        self.unclear = unclear


def _settle(state: RunState, device: dict) -> None:
    """Forget what a fresh read shows is over.

    An unconfirmed command is forgotten once a report newer than both the
    first report read after it (Pentair's clock) and the write itself (Home
    Assistant's) shows its effect. A newer report without it proves nothing,
    as it can still be on its way. If the command's own wait read no report,
    this read's report becomes that first one, and a newer report decides.

    One no report has shown by `UNCONFIRMED_EXPIRY` after it was sent is
    taken as dropped and forgotten too.

    An owed enable is forgotten once the pump reads enabled with no command
    unconfirmed: enabled by us, or in the app.
    """
    fields = device["fields"]
    if state.unconfirmed is not None:
        if state.unconfirmed_since is None:
            state.unconfirmed_since = last_report(device)
        elif (
            reported_after(device, state.unconfirmed_since)
            and state.unconfirmed_written is not None
            and reported_after(device, state.unconfirmed_written)
            and shows(state.unconfirmed, fields)
        ):
            if state.unconfirmed == STOP and (shown := last_report(device)):
                # The stop shown late: only a newer report shows it enabled
                state.owes_after = max(state.owes_after or 0, shown)
            state.forget()
        elif state.unconfirmed_written is not None and reported_after(
            device, state.unconfirmed_written + UNCONFIRMED_EXPIRY * 1000
        ):
            _LOGGER.debug(
                "Pump command %s was never shown, taking it as dropped",
                state.unconfirmed,
            )
            state.forget()
    _clear_owed(state, device)
    # Noted again now that what this report settles is settled: a start it
    # takes as dropped no longer hides the program it shows
    _note_program(state, device)
    # Every trusted read a command or a poll makes is part of the watch a
    # waiting stop keeps of the heater, whatever the command then does
    _watch_pending(state, device)


def _clear_owed(state: RunState, device: dict) -> None:
    """Drop an owed enable once a report newer than the stop shows it enabled."""
    if (
        state.owes_enable
        and state.unconfirmed is None
        and enabled(device["fields"])
        and (state.owes_after is None or reported_after(device, state.owes_after))
    ):
        state.owes_enable = False
        state.enable_at = None
        state.held_since = None


def _note_heater_on(state: RunState, device: dict) -> None:
    """Note a trusted read that shows the heater on.

    Whether or not a stop waits: a stop made within the window after the
    heater was last seen on is refused (`_heater_cooling`), since the count
    can read 0 for minutes before a cool-down shows. A report older than
    the newest a waiting stop has seen is a cached one, from before what
    was last seen, and shows nothing new.
    """
    if not heater_on(device["fields"]):
        return
    report = last_report(device)
    if (
        report is not None
        and state.pending_newest is not None
        and report < state.pending_newest
    ):
        return
    state.heater_seen_on = _now_ms()
    state.heater_on_reads += 1


def _note_program(state: RunState, device: dict) -> None:
    """Note the program a trusted report shows running, for `_runs`.

    Kept while an override is shown in its place, dropped when the pump
    shows anything else. A report older than the last one noted is a cached
    one: which program is under an override can't be told from it, so what
    was known is dropped, and the switches read as the report shows.
    """
    fields = device["fields"]
    report = last_report(device)
    if (
        report is not None
        and state.program_report is not None
        and report < state.program_report
    ):
        state.last_program = None
        return
    if report is not None:
        state.program_report = report
    if running := running_program(fields):
        # Another program's start that no report has shown yet may still
        # take effect, under an override too, where it would not be seen:
        # then no program is taken to be the one running
        state.last_program = None if _other_start(state, running) else running
    elif not overridden(fields) or (
        state.last_program is not None and _other_start(state, state.last_program)
    ):
        # Not an override, or another program's start may have taken
        # effect under it: forgotten for good, not only while that start
        # is unconfirmed
        state.last_program = None


def _other_start(state: RunState, number: int) -> bool:
    """Return whether a start of another program is unconfirmed.

    As elsewhere: it is forgotten once a report shows it, a later command
    takes its place, or it is taken as dropped (`_settle`).
    """
    mine = (None, STOP, ENABLE, str(number))
    return state.unconfirmed not in mine or state.sending not in mine


def _runs(state: RunState | None, program: RunProgram, fields: Any) -> bool | None:
    """Return whether the pump runs the program, shown or under an override.

    None if it can't be read. Under an override the program is the one last
    read as running before it, if that is known.
    """
    running = is_running(program, fields)
    if running is None or running:
        return running
    return (
        state is not None
        and overridden(fields)
        and state.last_program == program.number
        and not _other_start(state, program.number)
    )


def program_on(
    hass: HomeAssistant, device_id: str, program: RunProgram, fields: Any
) -> bool | None:
    """Return whether a program's switch reads on, or None if unreadable."""
    return _runs(hass.data.get(DATA_RUN, {}).get(device_id), program, fields)


def _note_heater(state: RunState, device: Any) -> bool:
    """Note the heater read on in a report, and the program it shows,
    returning whether the report can be trusted at all."""
    if not isinstance(device, dict) or not isinstance(device.get("fields"), dict):
        return False
    if report_blocker(device, _now_ms()) is not None:
        return False
    _note_heater_on(state, device)
    _note_program(state, device)
    return True


def note_first_report(hass: HomeAssistant, device_id: str, device: Any) -> None:
    """Watch the report read at setup, as far as the heater goes.

    That one is read before the listener for `settle_from_report` is added,
    and a stop may be asked for before the next. A stop restored as waiting
    is checked against it too: it may show its run over, which a later
    report no longer would. Nothing is sent on it.
    """
    state = _state(hass, device_id)
    if not _note_heater(state, device):
        return
    before = _saved_view(state)
    _watch_pending(state, device)
    if _saved_view(state) != before:
        _async_save(hass)


def settle_from_report(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    device: Any,
) -> None:
    """Act on a polled report, between commands.

    Settles what is remembered: without this, a pump enabled in the app and
    later disabled there on purpose, with no program command in between,
    would still be owed an enable that undoes that. Then starts, in its own
    task, what a poll is there to send: an enable once it is due. It is
    checked again once it runs, as a command may have run while it waited.

    Skipped while a command runs, as its own reads decide, and for a report
    that can't be trusted. Only the heater is watched first, for every
    trusted report, a waiting stop's watch of it included: this is called
    for each read of the device, whatever made it (a command's reads for
    its confirmation, a speed or relay write's), so none of them goes
    unseen.
    """
    state = _state(hass, coordinator.device_id)
    trusted = _note_heater(state, device)
    if state.lock.locked() or state.starting:
        if trusted:
            # Watched all the same, for a waiting stop: a break in its
            # watch of the heater that only this report shows must not go
            # unseen because a command was running. Nothing is sent here
            before = _saved_view(state)
            _watch_pending(state, device)
            if _saved_view(state) != before:
                _async_save(hass)
        return
    if not trusted:
        # A waiting stop is not sent on such a report, but is still given
        # up at the half hour: reports that stay stale don't keep it
        if (
            state.pending_stop is not None
            and state.pending_asked is not None
            and _now_ms() >= state.pending_asked + HEATER_STOP_GIVE_UP * 1000
        ):
            _LOGGER.warning(
                "The pump was not stopped after the heater's cool-down: %s "
                "minutes after the stop was asked for, the device has no "
                "report that can be trusted. The pump is left as it is; stop "
                "it again if wanted",
                HEATER_STOP_GIVE_UP // 60,
            )
            # The heater was not watched: no stop on the old window
            state.cool_window_from = _now_ms()
            _drop_pending(state)
            _async_save(hass)
        return
    before = _saved_view(state)
    _note_heater_off_report(state, device)
    _settle(state, device)
    held = state.owes_enable
    _watch_disable(state, device)
    _check_interrupted(state, device, held)
    # Decided on every report, to keep its watch of the heater unbroken, but
    # sent only once the wait after a poll's failed command is over
    waited = _watch_pending(state, device) is not None
    # Home Assistant's clock stepped back
    state.stop_after = min(state.stop_after, _now_ms() + ENABLE_RETRY * 1000)
    action = (
        ("stop", "after the heater's cool-down")
        if waited and _now_ms() >= state.stop_after
        else _due(state, device)
    )
    if _saved_view(state) != before:
        _async_save(hass)
    if action is None:
        return
    state.starting = True
    try:
        hass.async_create_background_task(
            _async_poll_action(hass, coordinator, state, action),
            f"{DOMAIN} pump {action[0]} from a poll",
        )
    except BaseException:
        state.starting = False
        raise


def _saved_view(state: RunState) -> tuple:
    return (
        *_owed(state),
        state.stop_started,
        state.heater_off_at,
        state.heater_off_report,
        state.heater_off_seen,
        state.cool_window_from,
        # Saved as it moves, so a restart has the newest: once a report at
        # most, and only while a stop waits (half an hour at the longest)
        state.pending_newest,
        state.pending_stop,
        state.superseded_by,
        state.pending_asked,
        state.pending_program,
        # Not saved, but shown on the held-until sensor, so it is notified
        state.heater_cool_from,
    )


def _drop_pending(state: RunState) -> None:
    """Forget a stop waiting for the heater's cool-down."""
    state.pending_stop = None
    state.pending_asked = None
    state.pending_program = None
    state.heater_cool_from = None
    state.pending_report = None
    state.pending_count = None
    state.pending_seen = None
    state.cool_report = None
    state.pending_newest = None
    state.pending_heater_mark = state.heater_on_reads
    state.superseded_by = None
    state.stop_after = 0


def _supersede_pending(state: RunState, by: str) -> None:
    """Mark a waiting stop to be dropped: a newer request was made.

    The newest request wins, even one refused once it has reached the
    pump's own checks: the pump left running is the safe side for the
    heater. A request refused before that (Set pump speed with no target
    set) changes nothing.

    It is dropped at the request's own first trusted read, or the next
    poll's (`_watch_pending`), and not here: that read is watched first, so
    a gap in the reports, or a count that rose, still starts the window in
    which other stops are refused again before the request's own stop is
    decided. It is not sent in between.
    """
    if state.pending_stop is not None:
        state.superseded_by = by


def _watch_pending(state: RunState, device: dict) -> str | None:
    """Watch a trusted read for a waiting stop, then drop one superseded.

    Returns what `_pending_check` does, or None for a stop dropped here.
    """
    _note_heater_on(state, device)
    why = _pending_check(state, device)
    if state.pending_stop is not None and state.superseded_by:
        _LOGGER.info(
            "The pump's stop after the heater's cool-down is dropped: %s was "
            "asked for since",
            state.superseded_by,
        )
        _drop_pending(state)
        return None
    return why


def _run_ended(state: RunState, program: int | None, fields: Any) -> bool:
    """Return whether a report shows the run a program's stop is for has ended.

    The pump shows another menu: another program, or none. Not while it
    primes, which is a pause, nor while that program's own start is still
    unconfirmed and may yet arrive. A pump-off (`program` None) is for
    whatever runs, so its run never ends this way.
    """
    if program is None or (menu := shown_menu(fields)) is None:
        return False
    # Only idle or another program says so: any other menu (priming, or one
    # not known, such as the 9 seen while the heater fired) is not the end
    return 0 <= menu <= 4 and menu != program and state.unconfirmed != str(program)


def _pending_check(state: RunState, device: dict) -> str | None:
    """Decide a stop waiting for the heater's cool-down, on a trusted report.

    Returns why it is to be sent now (`PENDING_COOLED`), or None while it waits or once it is dropped. The report must be one
    `report_blocker` passes.

    It is sent once `HEATER_COOL_MIN` has passed since `heater_cool_from`
    by Home Assistant's clock, and from `cool_report` to this report by
    Pentair's, so a clock that jumps ahead doesn't shorten the wait,
    the heater-off has settled (`_heater_settling`) and the report reads the
    heater off and its cool-down count at 0. Nothing else counts as cooled:
    not a count that can't be read, nor one that seems stuck. Reports come a
    minute or more apart, so the wait only counts while the heater is
    watched without a break: a gap between reports by Pentair's clock, no
    newer report for as long by Home Assistant's (the same report read again
    and again, whatever time it carries), an unreadable heater mode or a
    count that rises (a heater cycle not seen) starts it again.

    Dropped, with the pump left running, when the heater reads on again,
    when the pump reads disabled (in the app: `_watch_disable` holds it),
    and `HEATER_STOP_GIVE_UP` after it was asked for. When the pump stops
    turning by itself while enabled (a timer or schedule ended), a pump-off
    still waits out the cool-down, as a schedule may start it again. A
    program's stop is dropped
    once the program that ran when it was asked for no longer runs: the run
    it was to end has ended, and another may have started.
    """
    if state.pending_stop is None:
        return None
    fields = device["fields"]
    now = _now_ms()
    count = cool_down_left(fields)
    # Home Assistant's clock stepped back: taken as asked now
    state.pending_asked = min(state.pending_asked or now, now)
    gave_up = now >= state.pending_asked + HEATER_STOP_GIVE_UP * 1000

    def give_up() -> None:
        _LOGGER.warning(
            "The pump was not stopped after the heater's cool-down: %s minutes "
            "after the stop was asked for, the cool-down has not read over "
            "(count: %s). The pump is left running; stop it again if wanted",
            HEATER_STOP_GIVE_UP // 60,
            "unreadable" if count is None else f"{count} s",
        )
        _drop_pending(state)

    report = last_report(device)
    # Older than the newest report seen for this stop: a cached read, or
    # Pentair's clock put back. What it shows is from before what was last
    # seen, so nothing is sent or dropped on it, however often it is read
    # and whatever was read in between, and the wait starts again. The
    # newest seen stays the mark and its count the one a later count is
    # compared with. If Pentair's clock was put back, no report decides
    # until it passes that mark again; the stop is given up at the half
    # hour if it has not
    if (
        report is not None
        and state.pending_newest is not None
        and report < state.pending_newest
    ):
        state.heater_cool_from = now
        state.cool_window_from = now
        state.cool_report = state.pending_newest
        if gave_up:
            give_up()
        return None
    if report is not None:
        state.pending_newest = report
    # Home Assistant's clock stepped back
    if state.pending_seen is not None:
        state.pending_seen = min(state.pending_seen, now)
    # Whether the watch of the heater was broken since the last report
    # seen, so that the wait starts again. Decided before anything drops
    # the stop below: the window in which other stops are refused
    # (`_heater_cooling`) starts again with it, and must whether or not
    # the stop goes on waiting
    broken = (
        heater_mode(fields) is None
        or report is None
        or state.heater_cool_from is None
        or state.pending_report is None
        # No newer report for too long by Home Assistant's clock: each
        # clock is only compared with itself
        or state.pending_seen is None
        or now - state.pending_seen > HEATER_WATCH_GAP * 1000
        # Reports were missed (one older than the last seen was dealt with
        # above)
        or report - state.pending_report > HEATER_WATCH_GAP * 1000
        # A count that rises is a cool-down begun since: a heater cycle that
        # no report showed
        or (
            count is not None
            and state.pending_count is not None
            and count > state.pending_count
        )
    )
    if broken:
        state.cool_window_from = now
    if gave_up:
        # After the break is noted, like every drop below
        give_up()
        return None
    if heater_on(fields) or (
        # Read on since the stop was queued, by a read that was not
        # watched here: another command's, while this one stood aside
        state.heater_on_reads != state.pending_heater_mark
    ):
        _LOGGER.warning(
            "The heater is on again, so the pump's stop after its cool-down "
            "is dropped and the pump left running"
        )
        _drop_pending(state)
        return None
    if (is_enabled := pump_enabled(fields)) is False:
        _LOGGER.info(
            "The pump was disabled elsewhere while its stop waited for the "
            "heater's cool-down: nothing is left to stop"
        )
        _drop_pending(state)
        return None
    if _run_ended(state, state.pending_program, fields):
        # Decided before anything else can put it off (a heater mode that
        # can't be read, say): a stop kept past its run would end a later one
        _LOGGER.info(
            "The run the pump's stop was asked for has ended while it waited "
            "for the heater's cool-down: nothing is left to stop"
        )
        _drop_pending(state)
        return None
    if broken:
        state.heater_cool_from = now
        state.cool_report = report
    else:
        # Home Assistant's clock stepped back
        state.heater_cool_from = min(state.heater_cool_from, now)
    if heater_mode(fields) is None:
        # Not watched until a report reads it again: the wait starts at
        # that one, however soon it follows
        state.pending_report = None
        state.pending_seen = None
        state.cool_report = None
        return None
    if report is not None and report != state.pending_report:
        state.pending_report = report
        state.pending_seen = now
    if count is not None:
        state.pending_count = count
    if report is None:
        return None
    if is_enabled is None or priming(fields):
        # Priming is a pause, not the end of a run: what the pump goes on
        # to run can't be told yet, and its flow comes back
        return None
    menu = shown_menu(fields)
    if menu is None or not (rpm_zero(fields) or turning(fields)):
        # What it runs, or whether it turns, can't be read
        return None
    if state.pending_program is not None and menu != state.pending_program:
        # Its start is not confirmed and may still arrive: the stop waits
        # for it, until the start is taken as dropped
        return None
    if rpm_zero(fields) and menu != 0:
        # A program still shown at no speed is a pause within its run. An
        # idle pump (a pump-off's run ended by itself) is no exception to
        # the wait: a schedule may start it again, which the heater can use
        return None
    if (
        now >= state.heater_cool_from + HEATER_COOL_MIN * 1000
        # And as long by Pentair's clock, from report to report
        and state.cool_report is not None
        and report is not None
        and report >= state.cool_report + HEATER_COOL_MIN * 1000
        and not _heater_settling(state, device)
        and count == 0
    ):
        return PENDING_COOLED
    return None


def pending_stop(hass: HomeAssistant, device_id: str) -> tuple[int, int | None] | None:
    """Return a stop waiting for the heater's cool-down, or None.

    When it was asked for, and the earliest it can be sent, in epoch ms by
    Home Assistant's clock. It is sent later than that while the cool-down
    count has not read 0. The earliest is None until the wait has a start:
    after a restart, that is the first report.
    """
    state = hass.data.get(DATA_RUN, {}).get(device_id)
    if state is None or state.pending_stop is None or state.pending_asked is None:
        return None
    if state.superseded_by:
        # As good as dropped: only its last read is still to be watched
        return None
    start = state.heater_cool_from
    return (
        state.pending_asked,
        None if start is None else start + HEATER_COOL_MIN * 1000,
    )


def _note_heater_off_report(state: RunState, device: dict) -> None:
    """Note the first report made after Home Assistant's heater-off."""
    if (
        state.heater_off_report is not None
        and state.heater_off_seen is None
        and (delivered := last_report(device)) is not None
        and delivered > state.heater_off_report
    ):
        state.heater_off_seen = delivered


def _heater_off_blocker(
    hass: HomeAssistant, state: RunState, device: dict
) -> str | None:
    """Check a heater-off on the write's own fresh read, just before it.

    Service mode or an alarm since refuses it, as it does every command.
    Otherwise this read's report is the last before the write: one newer is
    the first made after it.
    """
    if blocker := enable_blocker(device["fields"]):
        return blocker
    if (delivered := last_report(device)) is not None:
        state.heater_off_report = delivered
        state.heater_off_seen = None
        _async_save(hass)
    return None


def _heater_flow_blocker(state: RunState | None, device: dict) -> str | None:
    """Return why the heater needs the pump's flow left alone, or None.

    A speed write makes the pump prime, and to the running program it was
    seen to drop the pump to 0 rpm for about 30 s: the heater must not run,
    or cool down, with the pump off. `state` is None when Home Assistant has
    sent the pump no command, so there is no heater-off of its own to wait on.
    """
    fields = device["fields"]
    if state is not None and report_blocker(device, _now_ms()) is None:
        # A speed write's reads are part of the watch a waiting stop keeps:
        # the heater read on here drops it, though this write is refused
        _watch_pending(state, device)
    if heater_mode(fields) is None and HEATER in fields:
        return "whether the heater is on can't be read"
    if heater_on(fields):
        return "the heater is on and needs the pump's flow, so turn it off first"
    if (left := cool_down_left(fields)) is not None and left > 0:
        return "the heater's cool-down needs the pump's flow"
    if state is not None and _heater_settling(state, device):
        # An echo of the heater-off can read it off with no cool-down
        # before the device has either
        return (
            "the heater was turned off moments ago and its cool-down may not show yet"
        )
    if state is not None and (state.pending_stop is not None or _heater_cooling(state)):
        return (
            "the heater was on a few minutes ago and its cool-down needs the "
            "pump's flow"
        )
    return None


def speed_write_blocker(
    hass: HomeAssistant, device_id: str
) -> Callable[[dict], str | None]:
    """Return the check a program speed write runs on its own fresh read.

    It refuses the write while the heater needs the pump's flow, as Set pump
    speed does (see `_heater_flow_blocker`).
    """

    def blocker(device: dict) -> str | None:
        state = hass.data.get(DATA_RUN, {}).get(device_id)
        before = _saved_view(state) if state is not None else None
        reason = _heater_flow_blocker(state, device)
        if state is not None and _saved_view(state) != before:
            # This read dropped a waiting stop, or started its wait again
            _async_save(hass)
        return reason

    return blocker


def _heater_cooling(state: RunState) -> int:
    """Return the seconds left in which a heater that was on may still
    need the pump, or 0.

    `HEATER_COOL_WINDOW` by Home Assistant's clock from the latest of: the
    heater-off Home Assistant made, a trusted read showing the heater on
    (whoever turned it off after), and a waiting stop's watch of the heater
    starting again. A stop waiting for the cool-down keeps a stricter watch
    of its own (`_pending_check`); this covers a stop, or a speed write,
    made with none waiting: one dropped by a newer request, say, or the
    heater turned off in the app.
    """
    now = _now_ms()
    # Home Assistant's clock stepped back: taken as written now
    if state.heater_off_at is not None:
        state.heater_off_at = min(state.heater_off_at, now)
    if state.cool_window_from is not None:
        state.cool_window_from = min(state.cool_window_from, now)
    if state.heater_seen_on is not None:
        state.heater_seen_on = min(state.heater_seen_on, now)
    starts = [
        at
        for at in (state.heater_off_at, state.cool_window_from, state.heater_seen_on)
        if at is not None
    ]
    if not starts:
        return 0
    left = max(starts) + HEATER_COOL_WINDOW * 1000 - now
    return max(0, -(-left // 1000))


def _heater_settling(state: RunState, device: dict) -> bool:
    """Return whether a heater-off Home Assistant wrote may not show yet.

    Until `HEATER_OFF_SETTLE` has passed since the write (`heater_off_at`:
    its confirmation, when there was one) by Home Assistant's
    clock, and the device has reported for as long after its first report
    newer than the one before the write, by Pentair's clock. Each clock is
    only compared with itself, so neither one running ahead, nor a report
    that was already old at the write, shortens the wait. It ends after
    `HEATER_OFF_SETTLE_MAX` by Home Assistant's clock whatever the reports
    say, so a Pentair clock that jumps back can't hold it.
    """
    if state.heater_off_at is None:
        return False
    now = _now_ms()
    # Home Assistant's clock stepped back: taken as written now
    state.heater_off_at = min(state.heater_off_at, now)
    if now < state.heater_off_at + HEATER_OFF_SETTLE * 1000:
        return True
    if now >= state.heater_off_at + HEATER_OFF_SETTLE_MAX * 1000:
        return False
    if state.heater_off_report is None:
        return not reported_after(
            device, state.heater_off_at + HEATER_OFF_SETTLE * 1000
        )
    _note_heater_off_report(state, device)
    return state.heater_off_seen is None or not reported_after(
        device, state.heater_off_seen + HEATER_OFF_SETTLE * 1000
    )


def _check_interrupted(state: RunState, device: dict, held: bool) -> None:
    """Decide a saved stop start, found after a restart, on a trusted report.

    A hold `_watch_disable` just started for it is flagged interrupted: Home
    Assistant may have stopped while that stop went out. Only a label: the
    hold and its enable are what they would be without it. Kept, for the
    next report, while this one settles nothing (the pump still turning, or
    its enabled state unclear). A newer enabled report ends it, so a stop
    that lands only after one leaves its hold unlabelled: the label is best
    effort, and the hold is the same either way.
    """
    if state.stop_started is None:
        return
    if not held and state.owes_enable and state.hold == HOLD_PUMP_OFF:
        state.interrupted_hold = state.held_since
        _LOGGER.warning(
            "The pump reads disabled after a restart, and Home Assistant may "
            "have stopped while sending it a stop: held off as turned off, "
            "enabled again in %s hours. Resume schedule ends the hold",
            HOLD // 3600,
        )
    elif not held and (
        pump_enabled(device["fields"]) is not True
        # An enabled report from before the stop says nothing about it. A
        # report trusted at all is newer than a stop minutes old, so clocks
        # that differ can't keep the start long
        or not reported_after(device, state.stop_started)
    ):
        return
    state.stop_started = None


def _watch_disable(state: RunState, device: dict) -> None:
    """Hold off a pump that reads disabled when nothing here disabled it.

    That is a disable in the app, or from before Home Assistant ran. It is
    treated as the pump turned off: enabled again after `HOLD`.
    """
    fields = device["fields"]
    if (
        state.owes_enable
        # A command still on its way may be what disabled it, unless the
        # heater is on: it must not run with the pump disabled, whatever is
        # unconfirmed
        or (state.unconfirmed is not None and not heater_on(fields))
        or pump_enabled(fields) is not False
        or turning(fields)
    ):
        return
    now = _now_ms()
    state.owes_enable = True
    state.owes_after = last_report(device)
    state.enable_at = now + HOLD * 1000
    state.held_since = now
    state.hold = HOLD_PUMP_OFF
    _LOGGER.info(
        "The pump reads disabled, not by Home Assistant; it is enabled again in "
        "%s hours unless turned off again",
        HOLD // 3600,
    )


def _due(state: RunState, device: dict) -> tuple | None:
    """Return what a poll should send now, or None."""
    fields = device["fields"]
    now = _now_ms()
    if now < state.poll_after:
        # A poll's last enable failed; wait before the next
        return None
    if (
        state.owes_enable
        and (
            state.unconfirmed is None
            # The heater must not run with the pump disabled: whatever is
            # unconfirmed, a dropped enable included, the enable is sent
            or heater_on(fields)
        )
        and pump_enabled(fields) is False
        and not turning(fields)
        and (
            # The heater needs the pump, so it ends a hold
            heater_on(fields)
            # No time set means due: an owed enable is never left waiting
            or state.enable_at is None
            or now >= state.enable_at
        )
    ):
        return ("enable",)
    return None


async def _async_poll_action(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    state: RunState,
    action: tuple,
) -> None:
    """Send what a poll found due, logging rather than raising a failure."""
    try:
        await _async_locked(
            hass,
            state,
            lambda: _async_poll_command(hass, coordinator, state, action),
            f"{DOMAIN} pump {action[0]} from a poll",
        )
    except HomeAssistantError as err:
        if action[0] == "stop":
            state.stop_after = _now_ms() + ENABLE_RETRY * 1000
        else:
            state.poll_after = _now_ms() + ENABLE_RETRY * 1000
        _LOGGER.warning("Pump %s from a poll: %s", action[0], err)
    finally:
        state.starting = False


async def _async_poll_command(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    state: RunState,
    action: tuple,
) -> None:
    """Send what a poll found due: an enable, or a stop that waited for the
    heater's cool-down. The lock is held by the caller.

    A command run while this waited for the lock (a pump-off renewing the
    hold, say), or a change in the app, may have made it no longer due, so
    it is checked again on the command's own fresh read, the last before the
    write.
    """
    if action[0] == "stop":
        await _async_pending_stop(
            hass, coordinator, state, VERIFY_TIMEOUT, VERIFY_INTERVAL
        )
        return
    await _async_pump_on(
        hass, coordinator, state, VERIFY_TIMEOUT, VERIFY_INTERVAL, from_poll=True
    )


async def _async_pending_stop(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    state: RunState,
    verify_timeout: float,
    verify_interval: float,
) -> None:
    """Send a stop that waited for the heater's cool-down, if still due.

    The lock is held by the caller. Decided again on this fresh read. A
    refusal before the stop is written leaves it waiting, for a later poll.
    """
    prefix = "Unable to stop the pump after the heater's cool-down"
    device = await _async_read_checked(coordinator, prefix)
    _settle(state, device)
    if (why := _watch_pending(state, device)) is None or state.pending_stop is None:
        return
    await _async_stop_checked(
        hass,
        coordinator,
        state,
        device,
        state.pending_stop,
        prefix,
        verify_timeout,
        verify_interval,
        pending=why,
    )


async def async_set_pump_enabled(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    want_on: bool,
    *,
    verify_timeout: float = VERIFY_TIMEOUT,
    verify_interval: float = VERIFY_INTERVAL,
) -> None:
    """Enable the pump, or stop it and hold it off for `HOLD`.

    Raises `HomeAssistantError` unless it is confirmed. Turning a disabled
    pump off again starts its hold again.
    """
    state = _state(hass, coordinator.device_id)

    def make() -> Coroutine[Any, Any, None]:
        if want_on:
            return _async_pump_on(
                hass, coordinator, state, verify_timeout, verify_interval
            )
        return _async_pump_off(
            hass, coordinator, state, verify_timeout, verify_interval
        )

    await _async_locked(
        hass, state, make, f"{DOMAIN} pump {'enable' if want_on else 'off'}"
    )


async def async_resume_schedule(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    *,
    verify_timeout: float = VERIFY_TIMEOUT,
    verify_interval: float = VERIFY_INTERVAL,
) -> None:
    """Stop what the pump is doing and enable it.

    The pump's schedules then decide what it runs, which ends a run that Set
    pump speed started. Speeds are left as they are. A resume that
    would stop the pump is refused while the heater is on, or its cool-down
    runs.
    """
    state = _state(hass, coordinator.device_id)
    await _async_locked(
        hass,
        state,
        lambda: _async_resume(
            hass, coordinator, state, verify_timeout, verify_interval
        ),
        f"{DOMAIN} pump resume schedule",
    )


async def _async_pump_on(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    state: RunState,
    verify_timeout: float,
    verify_interval: float,
    *,
    from_poll: bool = False,
) -> None:
    """Enable the pump, ending any hold. The lock is held by the caller.

    From a poll, only if the enable is still due on this read.
    """
    prefix = "Unable to enable the pump"
    if not from_poll:
        _supersede_pending(state, "Pump enabled on")
    device = await _async_read_checked(coordinator, prefix)
    _settle(state, device)
    fields = device["fields"]
    if from_poll and _due(state, device) != ("enable",):
        return
    if (
        pump_enabled(fields) is True
        and state.unconfirmed in (None, ENABLE)
        and state.owes_enable
        and state.owes_after is not None
        and not reported_after(device, state.owes_after)
    ):
        # A report older than the stop, still fresh, may be from before the
        # stop acted: it doesn't show the pump enabled now. As for Resume,
        # the hold ends and the enable is due at once: a poll sends it once a
        # report newer than the stop shows the pump disabled, and drops it
        # once one shows it enabled
        state.enable_at = _now_ms()
        state.held_since = None
        return
    if pump_enabled(fields) is True and state.unconfirmed in (None, ENABLE):
        state.owes_enable = False
        state.enable_at = None
        state.held_since = None
        return
    if pump_enabled(fields) is None:
        raise HomeAssistantError(
            f"{prefix}: whether it is enabled can't be read, nothing sent"
        )
    if state.unconfirmed == STOP and not (
        # The pump reads disabled, so the stop has shown; the heater must not
        # run with it disabled
        heater_on(fields) and pump_enabled(fields) is False
    ):
        raise HomeAssistantError(
            f"{prefix}: an earlier stop is not confirmed and may still disable "
            "it; try again once a device report shows it, or after 15 minutes, "
            "nothing sent"
        )
    if blocker := enable_blocker(fields):
        raise HomeAssistantError(f"{prefix}: {blocker}, nothing sent")
    if turning(fields):
        raise HomeAssistantError(
            f"{prefix}: it is still slowing down from a stop; try again in a "
            "minute, nothing sent"
        )
    _check_can_send(coordinator, prefix)
    # The hold ends now: an enable that is not confirmed is due at once, so a
    # poll sends it again once it is taken as dropped
    state.owes_enable = True
    state.enable_at = _now_ms()
    state.held_since = None
    await _async_enable(
        hass,
        coordinator,
        "Unable to enable the pump:",
        state,
        verify_timeout,
        verify_interval,
    )


async def _async_pump_off(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    state: RunState,
    verify_timeout: float,
    verify_interval: float,
) -> None:
    """Stop the pump and hold it off. The lock is held by the caller."""
    prefix = "Unable to turn the pump off"
    device = await _async_read_checked(coordinator, prefix)
    _settle(state, device)
    fields = device["fields"]
    if (
        pump_enabled(fields) is False
        and state.unconfirmed in (None, STOP)
        and not turning(fields)
    ):
        if heater_on(fields):
            # A poll enables a disabled pump for the heater, so a hold now
            # would be undone at once
            raise ServiceValidationError(
                f"{prefix}: the heater is on, and Home Assistant enables the "
                "pump for it; turn the heater off first, nothing sent"
            )
        # Already off: start the hold again
        now = _now_ms()
        state.owes_enable = True
        state.owes_after = max(state.owes_after or 0, last_report(device) or 0)
        state.enable_at = now + HOLD * 1000
        state.held_since = now
        state.hold = HOLD_PUMP_OFF
        return
    await _async_stop_checked(
        hass,
        coordinator,
        state,
        device,
        ENABLE_AFTER_HOLD,
        prefix,
        verify_timeout,
        verify_interval,
    )


async def _async_resume(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    state: RunState,
    verify_timeout: float,
    verify_interval: float,
) -> None:
    """Stop and enable the pump now. The lock is held by the caller."""
    prefix = "Unable to resume the schedule"
    _supersede_pending(state, "Resume schedule")
    device = await _async_read_checked(coordinator, prefix)
    _settle(state, device)
    fields = device["fields"]
    if pump_enabled(fields) is False and not turning(fields):
        await _async_pump_on(hass, coordinator, state, verify_timeout, verify_interval)
        return
    if (
        pump_enabled(fields) is True
        and not turning(fields)
        and not priming(fields)
        # A start on its way would run its program after this: stopping
        # supersedes it, as for a running one
        and state.unconfirmed in (None, STOP, ENABLE)
    ):
        if state.unconfirmed == STOP:
            raise HomeAssistantError(
                f"{prefix}: an earlier stop is not confirmed and may still disable "
                "the pump; try again once a device report shows it, or after 15 "
                "minutes, nothing sent"
            )
        # Idle and enabled: the schedules already decide. An enable still
        # owed is due at once, should a late stop show after all.
        if state.owes_enable:
            state.enable_at = _now_ms()
        state.held_since = None
        return
    if heater_on(fields):
        # Resuming would stop the pump the heater needs; a stop turns the
        # heater off instead, which a resume should not do
        raise ServiceValidationError(
            f"{prefix}: the heater is on and needs the pump, so it can't be "
            "stopped to resume; turn the heater off first, nothing sent"
        )
    await _async_stop_checked(
        hass,
        coordinator,
        state,
        device,
        ENABLE_NOW,
        prefix,
        verify_timeout,
        verify_interval,
    )


async def _async_read_checked(
    coordinator: PentairDeviceDataUpdateCoordinator, prefix: str
) -> dict:
    """Read the device, raising unless its report can be trusted."""
    if (device := await _async_read(coordinator)) is None:
        raise HomeAssistantError(f"{prefix}: its state can't be read, nothing sent")
    if blocker := report_blocker(device, _now_ms()):
        raise HomeAssistantError(f"{prefix}: {blocker}, nothing sent")
    return device


async def _async_stop_checked(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    state: RunState,
    device: dict,
    intent: str,
    prefix: str,
    verify_timeout: float,
    verify_interval: float,
    *,
    pending: str | None = None,
) -> None:
    """Stop whatever the pump runs, after the checks a program's stop makes."""
    fields = device["fields"]
    if blocker := enable_blocker(fields):
        raise HomeAssistantError(f"{prefix}: {blocker}, nothing sent")
    if state.unconfirmed == STOP:
        raise HomeAssistantError(
            f"{prefix}: an earlier stop is not confirmed and may still disable "
            "the pump; try again once a device report shows it, or after 15 "
            "minutes, when it is taken as dropped, nothing sent"
        )
    if blocker := stop_blocker(fields):
        raise HomeAssistantError(f"{prefix}: {blocker}, nothing sent")
    await _async_stop(
        hass,
        coordinator,
        state,
        device,
        intent,
        prefix,
        "The pump stopped, but",
        verify_timeout,
        verify_interval,
        pending=pending,
    )


async def async_set_manual_speed(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    value: float,
    *,
    verify_timeout: float = VERIFY_TIMEOUT,
    verify_interval: float = VERIFY_INTERVAL,
) -> None:
    """Run the pump at a speed, as the manual program (see `manual_program`).

    The pump has no separate running speed, so this writes the manual
    program's own speed, if it differs, and then starts that program, which
    overrides any schedule. Resume schedule ends the run. The program keeps
    the speed for later runs; scheduled programs' speeds are never written.

    Any program speed write makes the pump prime for up to a minute, whatever
    program it runs (seen on an IntelliConnect), so the flow drops. It is
    refused while the heater is on, unreadable, cooling down or was just
    turned off by Home Assistant, and, as the start would be, while the pump
    is disabled or can't be commanded: then nothing is written. All of this
    is checked again on the speed write's own fresh read.
    """
    prefix = f"Unable to set the pump's speed to {value}"
    if (rpm := requested_rpm(value)) is None:
        raise ServiceValidationError(
            f"{prefix}: it must be a whole number of rpm from {MIN_RPM} to "
            f"{MAX_RPM}, nothing sent"
        )
    prefix = f"Unable to set the pump's speed to {rpm} rpm"

    state = _state(hass, coordinator.device_id)
    # The speed write and the start run under the pump's command lock
    # together, so a Resume pressed meanwhile runs after the start and ends it
    await _async_locked(
        hass,
        state,
        lambda: _async_set_manual(
            hass, coordinator, state, rpm, prefix, verify_timeout, verify_interval
        ),
        f"{DOMAIN} pump set speed",
    )


async def _async_set_manual(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    state: RunState,
    rpm: int,
    prefix: str,
    verify_timeout: float,
    verify_interval: float,
) -> None:
    """Write the manual program's speed and start it. The lock is held."""
    _supersede_pending(state, "Set pump speed")

    def blocker(device: dict) -> str | None:
        fields = device["fields"]
        if reason := _heater_flow_blocker(state, device):
            return reason
        if state.unconfirmed == STOP:
            # The start would be refused, after the speed was written
            return "an earlier stop is not confirmed and may still stop the pump"
        return start_blocker(fields)

    # A fresh read: the heater, or which program runs, may have changed since
    # the last poll
    device = await _async_read_checked(coordinator, prefix)
    _settle(state, device)
    if (program := manual_program(device["fields"])) is None:
        raise ServiceValidationError(
            f"{prefix}: no program runs only when started (all run on a "
            "schedule, or a program's mode can't be read), nothing sent"
        )
    if reason := blocker(device):
        raise ServiceValidationError(f"{prefix}: {reason}, nothing sent")
    # The speed write makes the pump prime, when the running program doesn't
    # read as running. Taken again on the write's own read, the last before
    # the prime: another program may have started since this one
    was_running = is_running(program, device["fields"]) is True

    def still_allowed(device: dict) -> str | None:
        # Checked again on the speed write's own fresh read, so a change
        # since the first read writes nothing
        if manual_program(device["fields"]) != program:
            return f"program {program.number} no longer runs only when started"
        return blocker(device)

    writes = False
    # A prime already under way hides which program it starts: it may be
    # this one's, which a start would only prime again
    primed_before = False

    def before_write(device: dict) -> str | None:
        nonlocal was_running, writes, primed_before
        was_running = is_running(program, device["fields"]) is True
        primed_before = priming(device["fields"]) is True
        # As `async_set_field` decides: it sends nothing when the speed is
        # already the target and no earlier write of it is unconfirmed
        speed_state = hass.data.get(DATA_PROGRAMS, {}).get(
            (coordinator.device_id, program.number)
        )
        writes = speed(PUMP_PROGRAMS[program.number - 1], device["fields"]) != rpm or (
            speed_state is not None and speed_state.unconfirmed is not None
        )
        return still_allowed(device)

    # Writes nothing if the program already has the speed
    await async_set_program_speed(
        hass,
        coordinator,
        PUMP_PROGRAMS[program.number - 1],
        rpm,
        verify_timeout=verify_timeout,
        verify_interval=verify_interval,
        unless=before_write,
    )

    def still_wanted(device: dict) -> str | None:
        if (was_running or primed_before) and priming(device["fields"]):
            # A prime that showed only after the wait: it may be this
            # program's own, which a start would only prime again
            return (
                "the pump is priming again, so whether "
                f"program {program.number} still runs can't be told; check "
                "the Pentair Home app"
            )
        # The program's own speed number may be writing another speed, held
        # under the program's lock or sent and not yet confirmed: a report
        # can still show this speed while that write is about to land, and a
        # start then would run at a speed not asked for
        speed_state = hass.data.get(DATA_PROGRAMS, {}).get(
            (coordinator.device_id, program.number)
        )
        if speed_state is not None and (
            speed_state.lock.locked() or speed_state.unconfirmed is not None
        ):
            return (
                f"another speed write to program {program.number} is still "
                "pending, so it was not started"
            )
        # The program's own speed number, or the app, may have changed its
        # speed since the write: it isn't started at a speed not asked for
        if speed(PUMP_PROGRAMS[program.number - 1], device["fields"]) != rpm:
            return (
                f"program {program.number}'s speed was changed since it was "
                "written, so it was not started"
            )
        return still_allowed(device)

    if (was_running and writes) or primed_before:
        # The write makes the pump prime, which hides what it runs: another
        # program may take over meanwhile. Wait for the prime to end,
        # so the start is sent only if this program no longer runs, and not
        # sent again into the prime of a program that does. A prime already
        # under way before the write is waited out the same way, written or
        # not, since it may be this program starting.
        await _async_wait_primed(
            coordinator,
            program,
            prefix,
            verify_timeout,
            verify_interval,
            seen_prime=primed_before,
        )
    # Its own fresh read is checked again: the heater, the program's mode or
    # its speed may have changed during the speed write
    await _async_command(
        hass,
        coordinator,
        program,
        state,
        True,
        verify_timeout,
        verify_interval,
        unless=still_wanted,
    )


# Seen live, a speed write's prime showed at once and lasted 30-60 s: one
# not seen this long after the write was confirmed is over already
PRIME_SHOW_GRACE: Final = 20.0


async def _async_wait_primed(
    coordinator: PentairDeviceDataUpdateCoordinator,
    program: RunProgram,
    prefix: str,
    verify_timeout: float,
    verify_interval: float,
    *,
    seen_prime: bool = False,
) -> None:
    """Wait for the prime a speed write starts to show, then to end.

    A report not priming before the prime has shown may be from before the
    write took, so it does not end the wait at once. A prime not seen within
    `PRIME_SHOW_GRACE` is taken as over already, run while the write was
    confirmed, and the start is decided on a fresh read as usual.

    `seen_prime` is given for a prime already seen before the write: the
    first report not priming then ends the wait.
    """
    started = time.monotonic()
    deadline = started + verify_timeout
    grace = started + min(PRIME_SHOW_GRACE, verify_timeout)
    while True:
        device = await _async_read(coordinator)
        if device is not None and report_blocker(device, _now_ms()) is None:
            if priming(device["fields"]):
                seen_prime = True
            elif seen_prime:
                return
        if not seen_prime and time.monotonic() >= grace:
            return
        if time.monotonic() >= deadline:
            raise HomeAssistantError(
                f"{prefix}: program {program.number}'s speed was written, but "
                "the pump is still priming, so whether it still runs can't be "
                "told; nothing else sent, check the Pentair Home app"
            )
        await asyncio.sleep(verify_interval)


def held_since(hass: HomeAssistant, device_id: str) -> int | None:
    """Return when the pump was held off, in epoch ms, or None if it isn't."""
    if hold_until(hass, device_id) is None:
        return None
    return hass.data[DATA_RUN][device_id].held_since


def hold_kind(hass: HomeAssistant, device_id: str) -> str | None:
    """Return what the pump is held off for, or None if it isn't held or the
    kind is not known.
    """
    if held_since(hass, device_id) is None:
        return None
    return hass.data[DATA_RUN][device_id].hold


def hold_interrupted(hass: HomeAssistant, device_id: str) -> bool:
    """Return whether the pump's hold followed a stop Home Assistant may have
    cut off by stopping itself.
    """
    if (since := held_since(hass, device_id)) is None:
        return False
    return hass.data[DATA_RUN][device_id].interrupted_hold == since


def hold_until(hass: HomeAssistant, device_id: str) -> int | None:
    """Return when Home Assistant enables the held pump, in epoch ms, or None."""
    state = hass.data.get(DATA_RUN, {}).get(device_id)
    if state is None or not state.owes_enable or state.held_since is None:
        return None
    return state.enable_at


def _state(hass: HomeAssistant, device_id: str) -> RunState:
    return hass.data.setdefault(DATA_RUN, {}).setdefault(device_id, RunState())


async def async_run_program(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    program: RunProgram,
    want_on: bool,
    *,
    verify_timeout: float = VERIFY_TIMEOUT,
    verify_interval: float = VERIFY_INTERVAL,
) -> None:
    """Start or stop a program, raising `HomeAssistantError` unless confirmed."""
    state = _state(hass, coordinator.device_id)
    word = "start" if want_on else "stop"
    await _async_locked(
        hass,
        state,
        lambda: _async_command(
            hass,
            coordinator,
            program,
            state,
            want_on,
            verify_timeout,
            verify_interval,
        ),
        f"{DOMAIN} pump program {program.number} {word}",
    )


async def _async_locked(
    hass: HomeAssistant,
    state: RunState,
    make: Callable[[], Coroutine[Any, Any, None]],
    name: str,
) -> None:
    """Run a command under the device's lock, in its own task.

    As in `relay_control.async_set_relay`: the caller waits on its own
    future, so cancelling it leaves the command running and its error is
    still collected. What is remembered is saved once it ends.
    """
    await state.lock.acquire()
    try:
        task = hass.async_create_background_task(make(), name)
    except BaseException:
        state.lock.release()
        raise
    result: asyncio.Future[None] = hass.loop.create_future()

    def done(finished: asyncio.Task[None]) -> None:
        state.lock.release()
        _async_save(hass)
        err = None if finished.cancelled() else finished.exception()
        if result.done():
            if err is not None:
                _LOGGER.warning("%s: %s", name, err)
        elif finished.cancelled():
            result.cancel()
        elif err is not None:
            result.set_exception(err)
        else:
            result.set_result(None)

    task.add_done_callback(done)
    await result


async def _async_send(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    state: RunState,
    value: str,
    check: Callable[[Any], bool],
    verify_timeout: float,
    verify_interval: float,
) -> dict:
    """Send one ``c1`` value and wait for a newer report that shows its effect.

    Returns the device report that confirmed it. Raises `_WriteNotApplied` if it did not reach the device, and
    `_NotConfirmed` if no report confirmed it in time, in which case it is
    remembered as unconfirmed.
    """
    # Only a report newer than both of these confirms the command: the last
    # report on the first read after the write returned (by Pentair's clock),
    # and the moment the write was sent (by Home Assistant's). See
    # `relay_control` for what each rules out and their limits.
    cutoff: int | None = None
    written = _now_ms()
    unclear: str | None = None
    may_apply = True
    is_confirmed = False
    state.sending = value
    try:
        try:
            unclear = await _async_write(hass, coordinator, {COMMAND: value})
        except _WriteNotApplied:
            may_apply = False
            # It never reached the pump: nothing to count meanwhile
            state.sending = None
            raise

        deadline = time.monotonic() + verify_timeout
        while True:
            await asyncio.sleep(verify_interval)
            if not _is_current(coordinator):
                break
            if (device := await _async_read(coordinator)) is not None:
                if cutoff is None:
                    cutoff = last_report(device)
                elif (
                    reported_after(device, cutoff)
                    and reported_after(device, written)
                    and report_blocker(device, _now_ms()) is None
                    and check(device["fields"])
                ):
                    is_confirmed = True
                    # As for the relay, the latest command is taken to
                    # supersede an earlier unconfirmed one. A stop that
                    # arrives late anyway still leaves its enable owed,
                    # unless this report already shows the pump enabled.
                    state.forget()
                    state.sending = None
                    _clear_owed(state, device)
                    # Noted again now nothing is unconfirmed: the report
                    # that confirmed this shows the program that runs
                    _note_program(state, device)
                    return device
            if time.monotonic() >= deadline:
                break
    finally:
        # However this ends without confirmation (timeout, reload, an error,
        # or cancellation as Home Assistant stops), a sent command may still
        # apply
        state.sending = None
        if may_apply and not is_confirmed:
            state.unconfirmed = value
            state.unconfirmed_since = cutoff
            state.unconfirmed_written = written
    raise _NotConfirmed(unclear)


def _check_can_send(
    coordinator: PentairDeviceDataUpdateCoordinator, prefix: str
) -> None:
    """Raise unless a write can be sent."""
    if not _is_current(coordinator):
        raise HomeAssistantError(f"{prefix}: the integration reloaded, nothing sent")
    if not callable(getattr(coordinator.api, "update_device", None)):
        raise HomeAssistantError(
            f"{prefix}: the loaded pypentair can't write (0.6.0 or later is "
            "needed; restart Home Assistant), nothing sent"
        )


async def _async_command(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    program: RunProgram,
    state: RunState,
    want_on: bool,
    verify_timeout: float,
    verify_interval: float,
    unless: Callable[[dict], str | None] | None = None,
) -> None:
    """Run the command. The device's lock is held by the caller.

    `unless`, given the device as read for the command, returns why it is no
    longer wanted, which refuses it like any blocker.
    """
    prefix = f"Unable to {'start' if want_on else 'stop'} pump program {program.number}"
    if want_on:
        _supersede_pending(state, f"a start of program {program.number}")

    if (device := await _async_read(coordinator)) is None:
        raise HomeAssistantError(f"{prefix}: its state can't be read, nothing sent")
    if blocker := report_blocker(device, _now_ms()):
        raise HomeAssistantError(f"{prefix}: {blocker}, nothing sent")
    _settle(state, device)
    fields = device["fields"]
    # This read too: the program it shows, or the override over it
    _note_program(state, device)

    if want_on:
        if blocker := start_blocker(fields) or (unless(device) if unless else None):
            if _held(state) and pump_enabled(fields) is False:
                blocker = (
                    "the pump is held off, so turn Pump enabled on or press "
                    "Resume schedule first"
                )
            elif state.owes_enable and pump_enabled(fields) is False:
                blocker = (
                    "an earlier stop left the pump disabled, so turn a program "
                    "off to enable it again, or enable it in the Pentair Home app"
                )
            raise HomeAssistantError(f"{prefix}: {blocker}, nothing sent")
        # Another program's unconfirmed start may still arrive and replace
        # this one, so this start is sent again to be the latest
        other_start = state.unconfirmed not in (None, STOP, ENABLE, program.command)
        # Only what the report shows: under an override the program
        # remembered may be out of date (one started in the app), so the
        # start is sent
        if is_running(program, fields) and not other_start:
            if state.unconfirmed == STOP:
                # Sending the start again would not keep it from stopping
                # the program
                raise HomeAssistantError(
                    f"{prefix}: it is running, but an earlier stop is not "
                    "confirmed and may still stop it and disable the pump, "
                    "nothing sent"
                )
            return
        _check_can_send(coordinator, prefix)
        try:
            await _async_send(
                hass,
                coordinator,
                state,
                program.command,
                lambda f: started(program, f),
                verify_timeout,
                verify_interval,
            )
        except _WriteNotApplied as err:
            raise HomeAssistantError(f"{prefix}: {err}, nothing changed") from err
        except _NotConfirmed as err:
            raise HomeAssistantError(
                f"{prefix}: the device did not confirm it{_detail(err)}. It may "
                "still apply, so check the Pentair Home app"
            ) from err
        return

    if blocker := enable_blocker(fields):
        raise HomeAssistantError(f"{prefix}: {blocker}, nothing sent")
    if (
        not _runs(state, program, fields)
        and state.owes_enable
        and pump_enabled(fields) is False
        and state.unconfirmed in (None, ENABLE)
    ):
        if _held(state):
            # Held off on purpose: the program is already off, and turning
            # it off is not a request to end the hold
            return
        if turning(fields):
            raise HomeAssistantError(
                f"{prefix}: an earlier stop left the pump disabled, but it "
                "is still slowing down; try again in a minute, nothing sent"
            )
        # Only the enable is left to send
        _check_can_send(coordinator, prefix)
        await _async_enable(
            hass,
            coordinator,
            f"Pump program {program.number} stopped, but",
            state,
            verify_timeout,
            verify_interval,
        )
        return
    if state.unconfirmed == STOP and not _runs(state, program, fields):
        raise HomeAssistantError(
            f"{prefix}: an earlier stop is not confirmed and may still disable "
            "the pump; try again once a device report shows it, or after 15 "
            "minutes, when it is taken as dropped, nothing sent"
        )
    if blocker := stop_blocker(fields):
        raise HomeAssistantError(f"{prefix}: {blocker}, nothing sent")
    if priming(fields):
        raise HomeAssistantError(
            f"{prefix}: the pump is priming, so the program it is starting "
            "can't be told yet; try again in a minute, nothing sent"
        )
    # Paused within its run (still shown, at no speed) while a stop waits for
    # the heater's cool-down: this stop takes the waiting one's place
    paused = state.pending_stop is not None and shown_menu(fields) == program.number
    if not _runs(state, program, fields) and not paused:
        if state.unconfirmed != program.command:
            return
        if pump_enabled(fields) is False:
            # Disabled since, in the app: a stop and enable would undo that
            raise HomeAssistantError(
                f"{prefix}: its earlier start is not confirmed and may still "
                "arrive, but the pump is disabled, and stopping it would enable "
                "it again, nothing sent"
            )
        # The program's own start may still arrive, so it is stopped anyway,
        # unless that would stop something else the pump is doing
        if turning(fields):
            other = running_program(fields)
            doing = f"program {other}" if other else "what the pump is running"
            raise HomeAssistantError(
                f"{prefix}: its earlier start is not confirmed and may still "
                f"arrive, but stopping now would stop {doing}, nothing sent"
            )
    intent = (
        ENABLE_AFTER_SCHEDULE
        if scheduled_run(program, fields, _utcnow())
        else ENABLE_NOW
    )
    await _async_stop(
        hass,
        coordinator,
        state,
        device,
        intent,
        prefix,
        f"Pump program {program.number} stopped, but",
        verify_timeout,
        verify_interval,
        program=program,
    )


def _utcnow() -> datetime:
    """Return now, by the clock the rest of the remembered times use."""
    return dt_util.utc_from_timestamp(_now_ms() / 1000)


def _held(state: RunState) -> bool:
    """Return whether the pump is held off on purpose until a later time.

    Not an enable waiting to be tried again after a failure.
    """
    return (
        state.owes_enable
        and state.held_since is not None
        and state.enable_at is not None
        and state.enable_at > _now_ms()
    )


def _enable_at(intent: str, fields: Any) -> int:
    """Return when the enable after a stop is due, in epoch ms."""
    now = _now_ms()
    if intent == ENABLE_AFTER_HOLD:
        return now + HOLD * 1000
    if intent == ENABLE_AFTER_SCHEDULE and (
        clear := schedules_clear_at(fields, _utcnow())
    ):
        # Windows covering the whole day would hold it for good
        return min(
            max(now, int(clear.timestamp() * 1000)), now + WINDOW_HOLD_MAX * 1000
        )
    return now


async def _async_stop(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    state: RunState,
    device: dict,
    intent: str,
    prefix: str,
    stopped_text: str,
    verify_timeout: float,
    verify_interval: float,
    *,
    pending: str | None = None,
    program: RunProgram | None = None,
) -> None:
    """Stop the pump, then enable it now or later as `intent` says.

    `program` is the one a program's stop is for; None stops whatever runs.

    The heater must not run with the pump off, and its cool-down needs the
    pump. So with the heater on this turns the heater off, leaves the pump
    running and returns with the stop waiting: a poll sends it once the
    cool-down is over (`_pending_check`), and calls this with `pending` set
    to why. With the heater already off and its cool-down still running,
    and no stop waiting, it refuses.
    """
    fields = device["fields"]
    if pending is not None and heater_on(fields):
        # Decided on this same read, so not reached; never a heater-off
        # from a poll
        return
    if pending is None and state.pending_stop is not None:
        # A stop already waits for the cool-down, and still does after this
        # read (`_settle` watched it like a poll's, and would have dropped
        # it with the heater on again): this one takes its place, and the
        # wait goes on from where it was
        state.pending_stop = intent
        state.pending_program = None if program is None else program.number
        _async_save(hass)
        _LOGGER.info(
            "The pump already waits for the heater's cool-down to end, and is "
            "stopped then"
        )
        return
    if not heater_on(fields) and _heater_settling(state, device):
        # Checked first: an echo of the write can read the heater off and
        # the count 0 before the device has either. Not with the heater
        # reading on: turning it off again is what is wanted then, whether
        # the earlier heater-off never went out or was undone in the app
        raise ServiceValidationError(
            f"{prefix}: the heater was turned off moments ago and its cool-down "
            f"may not show yet; try again in {HEATER_OFF_SETTLE // 60} minutes, "
            "nothing sent"
        )
    if pending is None and not heater_on(fields) and (wait := _heater_cooling(state)):
        # No stop waits (a newer request dropped it, say), and the count
        # may read 0 minutes before the cool-down shows
        raise ServiceValidationError(
            f"{prefix}: the heater was on a few minutes ago and the pump is "
            "kept running for its cool-down; try again in "
            f"{-(-wait // 60)} minutes, nothing sent"
        )
    if heater_on(fields):
        # No stop waits here: one that did was dropped on this read, the
        # heater being on, or took this stop above
        asked = _now_ms()
        # The reports the write's own reads saw, by Pentair's clock
        seen: list[tuple[int, int | None]] = []
        ended: list[bool] = []

        # The newest report seen so far, by Pentair's clock
        newest_seen = [last_report(device)]

        def note_run(device: dict) -> None:
            # Only a report that can be trusted shows anything: an offline
            # or stale read carries fields from some earlier time, and so
            # does a cached one older than a report already seen
            if report_blocker(device, _now_ms()) is not None:
                return
            delivered = last_report(device)
            if delivered is None or (
                newest_seen[0] is not None and delivered < newest_seen[0]
            ):
                return
            newest_seen[0] = delivered
            # Settled as a poll would, which the held lock keeps from
            # running: a start that shows here is confirmed, so a later
            # read without it shows its run over
            _settle(state, device)
            if _run_ended(
                state, None if program is None else program.number, device["fields"]
            ):
                ended.append(True)

        def blocker(device: dict) -> str | None:
            # The write's own read before it is watched for the run's end too
            note_run(device)
            return _heater_off_blocker(hass, state, device)

        def observed(device: dict) -> None:
            _note_heater_off_report(state, device)
            note_run(device)
            if (delivered := last_report(device)) is not None:
                seen.append((delivered, cool_down_left(device["fields"])))

        # Set before the write, which may apply even if it isn't confirmed
        state.heater_off_at = asked
        state.heater_off_report = last_report(device)
        state.heater_off_seen = None
        # Saved, so a restart doesn't let a stop through before the
        # cool-down shows
        _async_save(hass)
        await async_set_field(
            hass,
            coordinator,
            state.heater,
            FieldWrite(
                key=HEATER,
                value=0,
                read=heater_mode,
                blocker=blocker,
                observed=observed,
                prefix=f"{prefix}: turning the heater off failed",
                name="pool heater off for a pump stop",
            ),
            verify_timeout=verify_timeout,
            verify_interval=verify_interval,
        )
        # Confirmed off. The wait counts from now, which is no earlier than
        # the report that showed it off: heater_off_at, from before the
        # write, can be minutes early
        now = _now_ms()
        # Counted from the confirmation too, for the settle check and for
        # the window in which other stops are refused: the write and its
        # reads can take longer than the time the window allows for them
        state.heater_off_at = now
        if ended:
            # A read made while the heater was turned off showed the run
            # over: a stop queued now would end a later run instead
            _LOGGER.info(
                "The heater was on, so Home Assistant turned it off. The run "
                "the stop was asked for ended meanwhile: nothing is left to stop"
            )
            _async_save(hass)
            return
        state.pending_stop = intent
        state.pending_asked = asked
        state.pending_program = None if program is None else program.number
        state.heater_cool_from = now
        # The newest report the write read, and the count it carried: a
        # higher count on the next report is a rise
        newest = max(seen, key=lambda read: read[0], default=None)
        state.pending_report = None if newest is None else newest[0]
        # The mark from the start: a cached report read first, older than
        # this one, decides nothing either
        state.pending_newest = state.pending_report
        state.pending_heater_mark = state.heater_on_reads
        state.cool_report = state.pending_report
        state.pending_count = None if newest is None else newest[1]
        state.pending_seen = now
        _async_save(hass)
        _LOGGER.info(
            "The heater was on, so Home Assistant turned it off and sent the "
            "pump no stop yet. The pump keeps running for the heater's "
            "cool-down, about %s minutes, and is stopped once it ends",
            HEATER_COOL_MIN // 60,
        )
        return
    if (left := cool_down_left(fields)) is not None and left > 0:
        raise ServiceValidationError(
            f"{prefix}: the heater is cooling down ({left} s left) and needs the "
            "pump until then; try again once it ends, nothing sent"
        )
    _check_can_send(coordinator, prefix)

    # Saved now, without waiting, so a restart before this command ends can
    # flag the hold that follows as interrupted. It is made before the owed
    # fields are set, so it saves no enable for this stop. Only a label: nothing decides a command on it.
    # The stop is written from here on, so one that waited is used up: a
    # failure is reported, not sent again by a later poll
    if pending is not None:
        _drop_pending(state)
        # The cool-down was watched to its end, so the heater-off needs
        # nothing more: a later stop or speed write is not refused for it
        state.heater_off_at = None
        state.heater_off_report = None
        state.heater_off_seen = None
        state.cool_window_from = None
        state.heater_seen_on = None
    state.stop_started = _now_ms()
    _async_save(hass)
    try:
        owed = _owed(state)
        state.settled = owed
        # Set before the write, so a stop cut short by a reload is still owed
        # its enable, which a poll then sends once the stop shows and it is due
        state.owes_enable = True
        state.owes_after = _now_ms()
        state.enable_at = _enable_at(intent, fields)
        state.held_since = None if intent == ENABLE_NOW else _now_ms()
        state.hold = HOLD_SCHEDULE if intent == ENABLE_AFTER_SCHEDULE else HOLD_PUMP_OFF
        try:
            device = await _async_send(
                hass, coordinator, state, STOP, stopped, verify_timeout, verify_interval
            )
            # Confirmed: its owed enable may be saved now
            state.settled = None
        except _WriteNotApplied as err:
            (
                state.owes_enable,
                state.owes_after,
                state.enable_at,
                state.held_since,
                state.hold,
                state.interrupted_hold,
            ) = owed
            raise HomeAssistantError(f"{prefix}: {err}, nothing changed") from err
        except _NotConfirmed as err:
            # The pump is not enabled now: a stop still on its way would disable
            # it after that
            later = (
                "enables the pump again once the stop shows"
                if intent == ENABLE_NOW
                else "keeps the pump off as asked once the stop shows"
            )
            raise HomeAssistantError(
                f"{prefix}: the device did not confirm the stop{_detail(err)}. It may "
                f"still apply and leave the pump disabled; Home Assistant {later}. "
                "Check the Pentair Home app"
            ) from err

        fields = device["fields"]
        if (confirmed_at := last_report(device)) is not None:
            state.owes_after = max(state.owes_after or 0, confirmed_at)
        if intent != ENABLE_NOW:
            # Held off: a poll sends the enable when it is due
            return
        # Stopped and disabled. Enable the pump again so its schedules run,
        # unless the report that showed the stop also shows a reason not to.
        if blocker := enable_blocker(fields):
            raise HomeAssistantError(
                f"{stopped_text} the pump was not enabled again as {blocker}. Its "
                "schedules won't run while it is disabled. Home Assistant tries "
                "again on a later poll, or enable it in the Pentair Home app"
            )
        await _async_enable(
            hass, coordinator, stopped_text, state, verify_timeout, verify_interval
        )

    finally:
        state.stop_started = None
        state.settled = None


async def _async_enable(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    stopped_text: str,
    state: RunState,
    verify_timeout: float,
    verify_interval: float,
) -> None:
    """Enable the pump after a stop, raising unless it is confirmed.

    A failure leaves the enable owed and due, so a later poll tries again.
    """
    retry = (
        "Its schedules won't run while it is disabled. Home Assistant tries "
        "again shortly, or enable it in the Pentair Home app"
    )
    if not _is_current(coordinator):
        raise HomeAssistantError(
            f"{stopped_text} the integration reloaded before the pump was "
            f"enabled again. {retry}"
        )
    try:
        await _async_send(
            hass, coordinator, state, ENABLE, enabled, verify_timeout, verify_interval
        )
    except _WriteNotApplied as err:
        # A retry, not a hold: commands don't treat the pump as held off
        state.enable_at = _now_ms() + ENABLE_RETRY * 1000
        # Polls wait as long, even with the heater on, which ends a wait
        # for enable_at
        state.poll_after = state.enable_at
        state.held_since = None
        raise HomeAssistantError(
            f"{stopped_text} enabling the pump again failed: {err}. {retry}"
        ) from err
    except _NotConfirmed as err:
        raise HomeAssistantError(
            f"{stopped_text} the device did not confirm the pump enabled "
            f"again{_detail(err)}. {retry}"
        ) from err
    state.owes_enable = False
    state.enable_at = None
    state.held_since = None


def _detail(err: _NotConfirmed) -> str:
    return f" (Pentair's reply was unclear: {err.unclear})" if err.unclear else ""
