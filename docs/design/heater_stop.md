# One-press stop with the heater on

How a pump stop asked for while the heater is on is carried out, and why.
The README has the rules a user needs; this note has the reasons, the
failure cases and what was measured on a live heater.

## The problem

The heater must not run with the pump off, and its cool-down needs the
pump's flow. One stop from Home Assistant should do the whole job: turn the
heater off, keep the pump running through the cool-down, then stop the
pump.

Seen on one IntelliConnect with an IntelliFlo VSF and a gas heater:

- The controller does not hold the pump for the cool-down. A disable made
  in the Pentair Home app went through with 171 s still on the count. So
  the cool-down has to be enforced here if it is to be enforced at all.
- The cool-down count (`htd14`, seconds) starts at about 290 to 300 when
  the heater goes off, not when a stop is asked for.
- The count can read 0 while the heater fires, and in the first report
  after the heater goes off. A 0 alone does not mean "nothing to cool".
- While the heater fires, the pump shows an override in place of its
  program: `ifs2` reads 9 and the speed is the heater's (3075 rpm). No
  field names the program underneath. The program's menu comes back when
  the override ends, which happened with 47 s left on the count in both
  runs where Home Assistant turned the heater off.
- Home Assistant sees the heater only in reports, 20 s to a minute or more
  apart.

## Behaviour

A stop asked for while the heater is on (`htd1` >= 1) becomes a heater
stop. Turning a program off, and Pump enabled off on a running pump, both
reach it.

1. Turn the heater off (`htd1` = 0), with the checks any command gets. If
   that write is not confirmed, nothing waits and the error says so.
2. Save a waiting stop: what was asked for (enable at once, after the
   schedule window, or after the 4 hour hold), when, and for a program's
   stop, which program.
3. Leave the pump running. The caller gets no error; the log has a line,
   the program's switch stays on, and the held-until sensor's
   `pending_stop_asked` and `pending_stop_earliest` attributes show the
   wait.
4. A poll sends the stop when all of these hold:
   - at least 5 minutes since the heater-off was confirmed, by Home
     Assistant's clock, and 5 minutes from report to report by Pentair's.
     A Pentair timestamp is never compared with Home Assistant's clock, so
     neither clock jumping ahead shortens the wait;
   - the heater-off has settled: 2 minutes by Home Assistant's clock, and
     reports spanning 2 minutes after the first report made since the
     write, by Pentair's. This lapses 10 minutes after the heater-off
     whatever the reports;
   - a trusted report (under 3 minutes old) reads the heater off and the
     count readable and at 0. Nothing else counts as cooled: not an
     unreadable count, not one that seems stuck.
5. The stop then runs as any stop does: the same checks, enable, holds and
   interrupted label.

With the heater already off and nothing waiting, a stop goes through at
once, unless the count runs or the heater was read on in the last 7.5
minutes (the 5 minute wait plus the 2.5 minutes a write may take to be
confirmed). That covers a heater turned off in the app, where the first
report can read the count at 0. Program speed writes and Set pump speed
are refused over the same period and while a stop waits: a speed write can
make the pump prime, which drops the flow.

### An unbroken watch

The 5 minutes count only while Home Assistant can see the heater. They
start again:

- after a restart of Home Assistant;
- when two trusted reports are more than 3 minutes apart, or none newer
  arrives for 3 minutes by Home Assistant's clock;
- when the heater's mode can't be read;
- when the count rises, which is a heater cycle Home Assistant missed;
- on a report older than one already seen (a cached read), which also
  decides nothing.

Every trusted read of the device goes through this watch where it arrives,
including the first read of a command that is then refused.

### What drops a waiting stop

The pump is left running in each case, which is the safe side for the
heater.

- The heater reads on again.
- Another request is made for the pump: a start, Pump enabled on, Resume
  schedule or Set pump speed, even one that is then refused. The newest
  request wins.
- The pump is disabled in the app. Nothing is left to stop, and it is held
  as any disable made outside Home Assistant is.
- 30 minutes after it was first asked for, with a warning in the log. A
  count that never reads 0, or can't be read, never stops the pump.

An earlier design stopped the pump after 15 minutes on a count that seemed
stuck. It was dropped: telling a stuck count from a live one, or from a
heater cycle hidden between two reports, could not be done safely.

Turning something off again while a stop waits takes the waiting stop's
place and keeps the wait. The 30 minutes still count from the first
request.

### A run that ends by itself

- A program's stop is for that program's run. It is dropped once a trusted
  report shows another program or none. It waits on while that program's
  own start is still unconfirmed.
- A waiting Pump enabled off still waits out the cool-down when the pump
  reads idle (no program shown, at 0 rpm), since a schedule may start the
  pump again. Its hold starts when the stop is sent.
- A pump that primes, or still shows its program at 0 rpm, is paused, not
  finished. The stop keeps waiting.

### Across a restart

The waiting stop is saved with the other run state once the heater-off is
confirmed. After a restart the same conditions apply and the 5 minutes
start again at the first report. A waiting stop past 30 minutes is dropped
and logged, not sent. A stop that waited is written once: if the write
fails, the log says so and it is not sent again.

## The program switch under an override

While the heater fires, every program switch used to read off, so none
could stop the pump.

Home Assistant now remembers the program last read as running. While the
override is shown and the pump is enabled and turning, that program's
switch reads on, and turning it off stops it like any stop.

It is forgotten:

- when the pump shows anything else;
- on a report older than the last one noted;
- across a restart of Home Assistant (it is not saved);
- when a start of another program sent from Home Assistant is being sent
  or is unconfirmed, and then for good under that override. The start may
  have taken effect where no report shows it.

Then the switches read off as before, and Pump enabled off is the way to
stop.

A start is still decided from what the report shows only. Under an
override it is sent even for the program remembered, and may not be
confirmed until the override ends.

## Times

| Constant | Value | For |
|---|---|---|
| `HEATER_COOL_MIN` | 5 min | Least wait after the heater-off is confirmed |
| `HEATER_OFF_SETTLE` | 2 min | Before a heater-off counts as settled |
| `HEATER_OFF_SETTLE_MAX` | 10 min | Where the settle check lapses |
| `HEATER_WATCH_GAP` | 3 min | Longest gap between reports in an unbroken watch |
| `HEATER_COOL_WINDOW` | 7.5 min | Stops refused after the heater was last read on |
| `HEATER_STOP_GIVE_UP` | 30 min | A waiting stop is dropped |

The 5 minutes come from the count's start of about 300 s. Revisit if a
heater's manual gives a number.

## Failure cases

| Case | Result |
|---|---|
| Heater-off write not confirmed | No stop waits; the error says so; nothing else sent |
| Count stays 0 | Stop sent after 5 minutes, on a settled report |
| Count counting down | Stop sent when it reads 0, after 5 minutes |
| Count stuck above 0, or unreadable | No stop; dropped with a warning at 30 minutes |
| Count rises | The 5 minutes start again from that report |
| Reports stale, or a gap over 3 minutes | No stop while stale; the 5 minutes start again after the gap |
| Heater turned on during the wait | Waiting stop dropped, pump keeps running |
| App disables the pump during the wait | Waiting stop dropped; held as a disable made outside Home Assistant |
| A timer or schedule ends during the wait | Pump enabled off waits on; a program's stop is dropped |
| Restart during the wait | Resumes; the 5 minutes start again; dropped past 30 minutes |
| Pentair refuses the stop before it is written | Left waiting, tried again after 5 minutes |
| The stop's write fails | Logged, not sent again |

## Known limits

- A heater turned on and off in the app between two reports, with no count
  showing after, can't be seen, and the pump could stop soon after it. No
  design that polls can close this. One short cycle in testing left no
  trace in any report: no heater mode, no count, no override.
- The waiting stop is saved only once the heater-off is confirmed, which
  can take up to 2.5 minutes. A restart inside that time leaves the heater
  off and the pump running with no stop waiting. Saving it before the
  write would let the write's own reads, which still show the heater on,
  drop it.
- A stop asked for a program whose own start has not shown yet waits for
  that start, but unconfirmed commands are not saved. After a restart the
  first report reads the pump idle and the stop is dropped; the start may
  then land with no stop waiting. Saving the unconfirmed start would let a
  stale one stop a later run instead.
- The mark that a newer request replaced a waiting stop is saved when that
  request ends, not when it is made. A crash in between restores the older
  stop.
- That the heater was read on in the last 7.5 minutes is not kept across a
  restart.
- If Home Assistant's clock is far behind at boot and then corrected, the
  7.5 minute refusal can end early. The count still refuses a stop while
  it runs.
- A program started in the app during an override can't be seen, so the
  switch may name the earlier program. Its stop still stops the pump, with
  the heater sequence.

Each leaves the pump running, or needs several unusual things at once (a
gap in the reports, a heater cycle inside it and a press within minutes).

## Not changed

- Stopping with the heater off.
- Resume schedule with the heater on still refuses if it would stop the
  pump. It hands the pump back to its schedule; it does not turn the
  heater off.
- The enable after a stop, the holds, and the interrupted label.
- A disable made in the app during the cool-down is not overridden.
- Pump enabled off on a pump already disabled is refused while the heater
  is on; a poll enables that pump for the heater.

## Live runs

One IntelliConnect, HA 2026.12.3, local time (UTC-7).

**Pump enabled off with the heater firing, 2026-12-25.** Quick clean
running; heater turned on in the app and read on at 19:43:26. It fired at
19:43:56: the menu went from 3 to 9 and power from about 1165 W to about
1450 W. Pump enabled off at 19:44:59.

- 19:45:02 heater reported off, no stop sent, pump running, count at 300.
- The sensor showed asked 19:44:59, earliest 19:50:20.
- 19:45:28 a program speed write was refused.
- About 19:49:26 the menu went back to 3, with 47 s on the count.
- 19:50:22 the count read 0; 19:50:28 the stop went out, then the hold.

**Heater turned off in the app, 2026-12-25.** Daily skim running on its
schedule. Heater read on from 20:09:07, off in the 20:11:38 report. Pump
enabled off at 20:11:53 was refused. The count read 0 in that first off
report, then 293, and reached 0 by 20:16:48. Daily skim off at 20:19:42
went through as a normal stop.

**Program switch off with the heater firing, 2026-12-25 to 26.** Quick
clean started from its switch at 23:52. Heater read on at 23:57:07 and
fired at 23:57:37 (menu 3 to 9); Quick clean still read on, the other
three switches off. Quick clean turned off at 23:57:50.

- 23:58:11 heater off, count 289, pump running, switch on, earliest
  00:03:11.
- 00:02:18 the program showed again, count 47.
- Between 00:04:18 and 00:04:28 the stop went out at count 0. By 00:05:08
  the pump was enabled again, with no hold.

Not run live: the 30 minute give-up, a restart during a wait or an
override, a start of another program during an override.

## Tests and review

The heater stop and the override have their tests at the end of
`tests/test_pump_schedule.py`. A mutation run over the heater code (87
mutants) is caught in full. Four checks survive removal alone on purpose,
because the same thing is done a second time elsewhere: the settle check
inside the cooled test, the clamp of a future-dated request on load, the
count of heater-on reads, and the watch a command makes of its own first
read.

Repeated adversarial review kept finding one more case of the same kind
late on: a read of the device that reached a decision without passing
through the watch of the heater, or a mark the watch keeps that an unusual
order of reports, clock change or restart could move. Three general rules
replaced the special cases: every report goes through the watch where it
arrives; a stop with none waiting is refused for the window after the
heater was last read on; and a report older than the newest seen decides
nothing. Review was stopped by choice, not because it ran dry. The cases
still known are under Known limits.
