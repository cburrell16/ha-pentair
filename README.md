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
