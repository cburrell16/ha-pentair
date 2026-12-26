<!-- BEGIN AUTO-GENERATED HEADER -->

[![Release](https://img.shields.io/github/v/release/natekspencer/ha-pentair?style=for-the-badge)](https://github.com/natekspencer/ha-pentair/releases)
[![Marketplace Badge](https://img.shields.io/badge/Marketplace-custom-41BDF5.svg?style=for-the-badge)](https://my.home-assistant.io/redirect/hacs_repository/?owner=natekspencer&repository=ha-pentair&category=integration)
[![Buy Me A Coffee/Beer](https://img.shields.io/badge/Buy_Me_A_☕/🍺-F16061?style=for-the-badge&logo=ko-fi&logoColor=white&labelColor=grey)](https://ko-fi.com/natekspencer)
[![Sponsor on GitHub](https://img.shields.io/badge/Sponsor_💜-6f42c1?style=for-the-badge&logo=github&logoColor=white&labelColor=grey)](https://github.com/sponsors/natekspencer)

![Downloads](https://img.shields.io/github/downloads/natekspencer/ha-pentair/total?style=flat-square)
![Latest Downloads](https://img.shields.io/github/downloads/natekspencer/ha-pentair/latest/total?style=flat-square)

<!-- END AUTO-GENERATED HEADER -->

<picture>
  <img alt="Pentair logo" src="custom_components/pentair_cloud/brand/logo.png">
</picture>

# Pentair Home for Home Assistant

Home Assistant integration for Pentair Home devices.

## IntelliVibe

IntelliVibe (`CLW1`) pool light controllers expose one light for each of the four zones:

- On / off
- Brightness from 10% to 100%
- RGB color
- White color temperature from 2000 K to 12000 K
- Color shows: Party, Romance, Caribbean, American, Royal, Deep Blue Sea, Rainbow, Stormy Night, Rave, Northern Lights, Candyland, and Lava Flow

Choosing a color clears the active show. Choosing a show clears the color. The controller also reports current draw (mA) and controller temperature.

Reserved device fields (`rsv*`, including location) are never written.

<!-- BEGIN AUTO-GENERATED INSTALLATION -->

<!-- ha-marketplace:exclude-start -->

## ⬇️ Installation

### Marketplace (Recommended)

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=natekspencer&repository=ha-pentair&category=integration)

1. Use the **My Home Assistant** badge above and confirm adding `natekspencer/ha-pentair` as a custom repository
2. Search for `Pentair Home` in **Settings** > **Marketplace** and select it
3. Select **Install**
4. Restart Home Assistant if prompted

> ℹ️ Requires Home Assistant 2026.1 or later. On versions before 2026.11, set up [HACS](https://hacs.xyz/docs/use/) first. The badge then opens HACS instead: add `natekspencer/ha-pentair` as a custom repository in HACS if it isn't offered, then search for `Pentair Home`, select **Download**, and restart Home Assistant.

### Manual

If you prefer manual installation:

1. Download or clone this repository
2. Copy the `custom_components/pentair_cloud` folder to your Home Assistant `custom_components` directory
3. Restart Home Assistant

> ⚠️ Manual installation will not provide automatic update notifications. Marketplace installation is recommended unless you have a specific need.

<!-- ha-marketplace:exclude-end -->

## ➕ Setup

Once installed, you can set up the integration by clicking on the following badge:

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=pentair_cloud)

Alternatively:

1. Go to [Settings > Devices & services](https://my.home-assistant.io/redirect/integrations/)
2. In the bottom-right corner, select **Add integration**
3. Type `Pentair Home` and select the **Pentair Home** integration
4. Follow the instructions to add the integration to your Home Assistant
<!-- END AUTO-GENERATED INSTALLATION -->

## 🔌 IntelliConnect relay switch

An IntelliConnect gets a switch for relay 1.

- **On** sets the relay to on, where it stays until it is turned off. If the relay's schedule already has it on and is not about to end, nothing is changed and the schedule turns it off as usual.
- **Off** returns the relay to its schedule. It is refused while the schedule is active or about to start, since the schedule would keep the relay on, and when the schedule can't be read.

A command waits for the IntelliConnect to report the new state, which usually takes under a minute, and fails if it hasn't after two and a half minutes. A failed command says whether anything was sent. If something was sent but not confirmed, the next command for that relay sends its state again instead of assuming nothing needs to change. Home Assistant forgets that after a restart.

Nothing is sent while the device is offline, has not reported for three minutes, or is in a mode the integration doesn't know. In the first two cases the switch is unavailable, and Home Assistant skips calls to an unavailable entity without an error.

Commands compare the times of the device's reports with Home Assistant's clock, so that clock needs to be right. If it is ahead, confirmation takes that much longer and reports look older than they are. Keep it within a minute: from about one to two minutes ahead, depending on how often the device reports, commands can time out unconfirmed and the switch can show unavailable. From two and a half minutes ahead commands always time out, and from three the switch is always unavailable. While it is unavailable, nothing is sent.

## 🌀 IntelliConnect pump program speeds

An IntelliConnect gets a number for the speed of each of its four pump programs, in rpm (450 to 3450, the IntelliFlo VSF's range). Setting one writes the program's speed and waits for a device report made after the write that carries the new speed, then the program uses it the next time it runs. Pentair returns a written value before the device has it, so this relies on the device's own reports replacing that value; nothing else in Pentair's data shows the pump took a speed.

A program is unavailable while the device is offline or hasn't reported for three minutes, and when its speed is not set in rpm (a flow program, say), since the unit of its value is then not known. As with the relay switch, Home Assistant skips calls to an unavailable entity without an error. A speed that was sent but not confirmed is sent again by the next command, until Home Assistant restarts. A speed write has been seen to make the pump prime, or stop for a few seconds when it is the program running, so nothing is sent while the heater is on or its cool-down runs, while whether it is on can't be read, or just after Home Assistant turned it off (see below). Programs are started and stopped with the switches below.

## 🕒 IntelliConnect relay schedule

Relay 1 also gets two times, its schedule's start and stop, shown and set in Home Assistant's time zone. The device keeps them in UTC, so where daylight saving time applies, a schedule set in summer runs an hour off in winter. A change waits for a device report made after the write that carries the new time, as pump speeds do, and is refused when the window would no longer run: a start at or after the stop, or a window crossing midnight UTC (which the device has not been seen to run), including a stop at midnight UTC unless the device already has one. Times must be whole minutes (unless saving the time shown), and a time skipped when clocks go forward is refused that day. To move a window across the current one, set the end that keeps it valid first. If a change to one end is not confirmed, the other end can't be changed until a later device report shows the change or that end is set again and confirmed, as its time may be only Pentair's copy of the write. An end can be set to the time it shows, unless the other end's change is unconfirmed; that clears such a change even if the window was since changed in the Pentair app. While that time is only Pentair's echo of this end's own unconfirmed change, it is checked like any new time.

A schedule change waits for any on or off command for the relay to finish, and the other way round, since those decide from the schedule. For the same reason, on and off are refused while a schedule change is unconfirmed, until a later device report shows it or that time is set again and confirmed. While the relay follows its schedule, a new window can switch it on or off straight away. An unconfirmed schedule change is forgotten when Home Assistant restarts.


## ▶️ IntelliConnect pump programs

An IntelliConnect also gets a switch for each of its four pump programs, named after the program in the Pentair Home app, and a "Pump enabled" binary sensor. A program's switch is on while the pump runs that program; it reads off while the pump primes before the program starts (about half a minute). Turning one on runs the program. Starting one while another program runs has not been watched on a device; the command is confirmed only once the device reports the requested program running.

The Pentair Home app has no stop that keeps the pump's schedules: stopping disables the pump, and schedules don't run until it is enabled again. So turning a switch off sends the stop, waits for the device to report the pump stopped, then enables the pump again, now or later:

- A program stopped while its own schedule window is open is held off until no window is open (at most a day), so a stop during a scheduled run ends the schedule for that run. Windows that overlap or meet are followed through: a program whose window sits inside another's is held until the outer window closes. The enable is sent a minute after.
- Any other run (a timer program, or a scheduled program started outside its window) is enabled at once, so the schedules run on.

The pump's schedules are read from the program mode fields (`ifd0`-`ifd3`; `2` is a schedule, as the app reads it) and their start and stop times (`ifd8`-`ifd15`, minutes after midnight UTC). If they can't be read, the pump is enabled at once.

A "Pump enabled" switch stops the pump and leaves it disabled for 4 hours, then Home Assistant enables it again; turning it off again while it is off starts the 4 hours again, and turning it on ends the hold and enables it at once (an enable not confirmed is sent again by a later poll). A pump that reads disabled when Home Assistant didn't disable it (in the app, or before Home Assistant ran) is treated the same way. A "Pump held until" sensor gives the time Home Assistant enables a held pump, with a `held_since` attribute and a `hold` attribute: `pump_off` for the pump turned off (here or in the app), `schedule` for a stop during a scheduled run, so an alert on a long hold can leave out the schedule's own. After a restart, a hold that may come from a stop Home Assistant sent just before it usually has an `interrupted: true` attribute, and a warning is logged. The label is best effort and can be missed: when Home Assistant exits before the stop's start is saved, or when the stop lands only after a report has shown the pump enabled. Labelled or not, the pump is still held as a disable in the app, since a stop cut off before its enable was saved can't be told from a deliberate disable. A "Resume schedule" button stops whatever the pump runs and enables it at once, ending any hold.

An enable Home Assistant owes is sent by a poll once it is due and a device report made after the stop shows the pump stopped, so a stop that was not confirmed in time, or an enable Pentair refused (tried again after 5 minutes), is put right without another command. What is owed is saved, so it is kept across a restart of Home Assistant. A command still unconfirmed is not: a stop that lands only after a restart reads as a disable made outside Home Assistant, and is held for 4 hours.

The heater must not run with the pump off, and its cool-down (counted down in `htd14`) needs the pump; the pump running with the heater off does no harm. So with the heater on, turning a program off, or the pump, turns the heater off and leaves the pump running, with the stop waiting: Home Assistant sends it by itself once the cool-down is over. That is when at least five minutes have passed since the heater-off was confirmed, by Home Assistant's clock and by the times on Pentair's reports both (so neither clock jumping ahead shortens it), the heater-off has settled (below), and a report reads the heater off and the count at 0. The five minutes start again whenever Home Assistant has not watched the heater without a break: after a restart, when two reports are more than three minutes apart or none newer arrives for three minutes, when the heater's mode can't be read, and when the count rises. A command's first read counts as watching too, even if the command is then refused. On 2026-12-24 the count first showed about two minutes after the heater went off, so expect about seven minutes in all. The program's switch stays on until the pump stops, and the held-until sensor's `pending_stop_asked` and `pending_stop_earliest` attributes show the wait (the earliest is empty after a restart until the first report, where the wait starts again).

The waiting stop is dropped, and the pump left running, when the heater reads on again; when another request is made for the pump (a start, Pump enabled on, Resume schedule or Set pump speed, even one the pump's own checks then refuse, though not a Set pump speed refused for want of a target); when the pump is disabled in the app, which is held as usual; and 30 minutes after it was asked for, with a warning in the log. So a count that never reads 0, or can't be read, never stops the pump: stop it again by hand. If the run ends by itself while a stop waits (the pump reads idle: no program shown, at 0 rpm), a waiting pump-off still waits out the cool-down, as a schedule may start the pump again, and its hold starts when it is sent. A program's stop is for that program's run: it is dropped once the pump shows another program or none (any other menu keeps it waiting), also when that is seen while the heater is being turned off, and it waits on while that program's own start is still unconfirmed. A pump that primes, or still shows its program at 0 rpm, is paused, not finished: the stop keeps waiting, and the cool-down is still waited out. Turning something off again while a stop waits takes its place and keeps the wait. Once a waiting stop is dropped, the cool-down is still kept: for 7.5 minutes after Home Assistant's heater-off was confirmed (or was written, if it was not confirmed and may still apply), any other stop is refused, a Resume that would stop the pump included, and so are program speed writes and Set pump speed, which are also refused while a stop waits. A report older than one already seen (a cached read) decides nothing and starts the five minutes again. That refusal ends when a waiting stop is sent, as the cool-down was then watched to its end. A stop that waited is written once: if the write fails, the log says so and it is not sent again. The waiting stop is saved across a restart, once the heater-off is confirmed: a restart in the up to 2.5 minutes before that leaves the heater off and the pump running, with no stop waiting. Home Assistant sees the heater only in reports a minute or more apart, so a heater turned on and off in the app between two reports, with no count showing after, can't be seen.

While the heater fires, the pump shows an override in place of its program (`ifs2` reads 9) and no field says which program is under it. The program last read as running keeps its switch on through that, so it can be turned off; after a restart of Home Assistant during an override, or once the pump has shown anything else, the switches read off and Pump enabled off stops the pump.

With the heater off and no stop waiting, a stop is refused while the cool-down count runs. It is also refused for 7.5 minutes after Home Assistant last read the heater on, whoever turned it off since (the app, say): the count can read 0 for the first minutes after a heater-off. That is not kept across a restart of Home Assistant. After Home Assistant turns the heater off, the heater-off is not taken as settled, and a stop with none waiting is refused, for two minutes by Home Assistant's clock, and until the device has reported for two minutes after its first report made since the write, by Pentair's clock: the write may not have reached the heater (Pentair echoes it at once), the count may not have started in the first reports, and either clock may be ahead of the other. The wait ends 10 minutes after the heater-off by Home Assistant's clock in any case, so a clock that jumps can't hold stops off for longer; the cool-down count still refuses a stop while it runs. The heater-off is refused in service mode or with an alarm, like any command. A Resume that would stop the pump is refused while the heater is on, rather than turning it off; on a disabled or idle pump it enables it as usual. With the heater on, a disabled pump is enabled by a poll even while another command is unconfirmed, and an enable that may have been dropped is sent again, 5 minutes apart. A device that doesn't report the count, or a count that can't be read with the heater off, doesn't block a stop. With the heater on, a held pump is enabled, as the heater needs it. So turning Pump enabled off on a pump already disabled is refused while the heater is on. The time Home Assistant last turned the heater off is saved, so a restart doesn't end that two-minute wait. Whether turning the heater on starts a disabled pump by itself has not been watched. Resume stops a program start that is not confirmed yet, so it doesn't run after the resume.

A "Pump speed target" number and a "Set pump speed" button run the pump at a chosen speed. Setting the target sends nothing. Pressing the button writes the target as the speed of the manual program, the lowest-numbered program that runs for a set time when started (a timer, not on a schedule), then starts that program unless it already runs, which overrides any schedule; Resume schedule ends the run and hands the pump back to its schedules. The pump has no separate running speed, so the manual program keeps the speed for later runs, and scheduled programs' speeds are never written. A program speed write has made an IntelliConnect pump prime for up to a minute (though not every time: on 2026-12-22 a write to an idle program and two writes to the running one showed no prime, the latter a gap of a few seconds), so the button is refused while the heater is on or its cool-down runs, while the pump is disabled or an earlier stop is not confirmed, and when no program is a timer (or a program's mode can't be read); then nothing is written. The heater and the program are checked again just before the speed write and the start. The target is kept across a restart, and until one is set it shows the manual program's speed.


Like the app, a command is refused, and nothing is sent, while the pump is in service mode or reports one of the alarms the app checks for, and a stop is refused while the heater's cool-down runs (see above). A start is refused while the pump is disabled, and a stop while the pump primes, as which program it is starting can't be told yet. Commands are confirmed from the pump's reported status in a device report made after the command. A start that was sent but not confirmed may still arrive, so turning that program off sends the stop even if it reads idle, unless another program is running, which the stop would end. As for the relay, the device is taken to act on commands in the order sent, so a later command supersedes an earlier unconfirmed one, and only the latest unconfirmed command is remembered. Starting a program while another program's start is unconfirmed sends the start again, so it is the latest. A stop that is unconfirmed refuses further commands that would be undone by it, until a device report shows it or 15 minutes pass without one, when it is taken as dropped. Its enable is still owed then, and sent by a poll once due. A program's name is read when the integration starts, so a rename in the app shows after a reload.
---

<!-- BEGIN AUTO-GENERATED FOOTER -->

## ❤️ Support Me

I maintain this Home Assistant integration in my spare time. If you find it useful, consider supporting development:

- 💜 [Sponsor me on GitHub](https://github.com/sponsors/natekspencer)
- ☕ [Buy me a coffee / beer](https://ko-fi.com/natekspencer)
- 💸 [PayPal (direct support)](https://www.paypal.com/paypalme/natekspencer)
- ⭐ [Star this project](https://github.com/natekspencer/ha-pentair)
- 📦 If you’d like to support in other ways, such as donating hardware for testing, feel free to [reach out to me](https://github.com/natekspencer)

## 📈 Star History

[![Star History Chart](https://api.star-history.com/svg?repos=natekspencer/ha-pentair)](https://www.star-history.com/#natekspencer/ha-pentair)

<!-- END AUTO-GENERATED FOOTER -->
