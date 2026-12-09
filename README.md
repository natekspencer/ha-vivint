<!-- BEGIN AUTO-GENERATED HEADER -->

[![Release](https://img.shields.io/github/v/release/natekspencer/ha-vivint?style=for-the-badge)](https://github.com/natekspencer/ha-vivint/releases)
[![Marketplace Badge](https://img.shields.io/badge/Marketplace-catalog-41BDF5.svg?style=for-the-badge)](https://my.home-assistant.io/redirect/hacs_repository/?owner=natekspencer&repository=ha-vivint&category=integration)
[![Buy Me A Coffee/Beer](https://img.shields.io/badge/Buy_Me_A_☕/🍺-F16061?style=for-the-badge&logo=ko-fi&logoColor=white&labelColor=grey)](https://ko-fi.com/natekspencer)
[![Sponsor on GitHub](https://img.shields.io/badge/Sponsor_💜-6f42c1?style=for-the-badge&logo=github&logoColor=white&labelColor=grey)](https://github.com/sponsors/natekspencer)

![Downloads](https://img.shields.io/github/downloads/natekspencer/ha-vivint/total?style=flat-square)
![Latest Downloads](https://img.shields.io/github/downloads/natekspencer/ha-vivint/latest/total?style=flat-square)

<!-- END AUTO-GENERATED HEADER -->

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="custom_components/vivint/brand/dark_logo.png">
  <img alt="Vivint logo" src="custom_components/vivint/brand/logo.png">
</picture>

# Vivint for Home Assistant

Home Assistant integration for a Vivint home security system.

This integration connects to Vivint's cloud using your Vivint account, the same one you use in the Vivint app. It does not connect directly to your panel and does not support legacy Alarm.com-based Vivint systems. Communication with Vivint is handled by the open-source [vivintpy](https://github.com/natekspencer/vivintpy) library.

## ✅ Requirements

- A Vivint account that you can still sign in to with the Vivint app. If you no longer have access to the app, for example after cancelling your Vivint service, this integration won't work.
- A panel supported by the current Vivint app. Legacy panels from before Vivint moved off Alarm.com are not supported.

<!-- BEGIN AUTO-GENERATED INSTALLATION -->

<!-- ha-marketplace:exclude-start -->

## ⬇️ Installation

### Marketplace (Recommended)

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=natekspencer&repository=ha-vivint&category=integration)

This integration is available in the Home Assistant Marketplace.

1. Use the **My Home Assistant** badge above, or in Home Assistant go to **Settings** > **Marketplace**
2. Search for `Vivint` and select it
3. Select **Install**
4. Restart Home Assistant if prompted

> ℹ️ Requires Home Assistant 2026.12 or later.

### Manual

If you prefer manual installation:

1. Download or clone this repository
2. Copy the `custom_components/vivint` folder to your Home Assistant `custom_components` directory. If this is your first custom component, you may need to create the directory.
   Example paths:
   - Hassio: `/config/custom_components`
   - Hassbian: `/home/homeassistant/.homeassistant/custom_components`
3. Restart Home Assistant

> ⚠️ Manual installation will not provide automatic update notifications. Marketplace installation is recommended unless you have a specific need.

<!-- ha-marketplace:exclude-end -->

## ➕ Setup

Once installed, you can set up the integration by clicking on the following badge:

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=vivint)

Alternatively:

1. Go to [Settings > Devices & services](https://my.home-assistant.io/redirect/integrations/)
2. In the bottom-right corner, select **Add integration**
3. Type `Vivint` and select the **Vivint** integration
4. Follow the instructions to add the integration to your Home Assistant
<!-- END AUTO-GENERATED INSTALLATION -->

## 📹 Camera streams

Each camera has two camera entities: one that streams in HD, such as `camera.driveway`, and one that streams in SD, such as `camera.driveway_sd`. The SD entity is disabled by default. Enable it for previews, dashboards or slow connections. Only streams that are in use are opened, but each one that is open is another connection to your camera.

If you set up the integration before this, and had turned off the old **HD Stream** option, your existing camera entities now stream in SD as before, and the HD entities are added disabled instead.

A camera can stream from three sources, tried in this order:

1. _Direct_ - straight from the camera on your network
2. _Internal_ - through your Vivint panel on your network
3. _External_ - through the Vivint cloud, for when your Vivint system and Home Assistant are on separate networks

Each camera streams from the first source that plays. It checks again when Home Assistant starts, when the camera comes back online, when its stream stops playing, and every hour while it's online and streams from a later source than its first, so it moves back to an earlier source once that plays again. Some cameras report direct access but don't stream directly; they use the internal source instead. The `stream_source` attribute of each camera entity says which source it streams from. This replaces the old **RTSP Stream** option.

To have a camera try another source first, set its **Preferred stream source** in the camera device's configuration. For example, choose _Internal_ if the direct stream plays but is slow to start. The camera streams from that source whenever it plays, and falls back to the others in the usual order when it doesn't, checking every hour for the preferred source to play again. _Auto_ uses the usual order, direct first. A preferred source that the camera doesn't have is skipped. The setting applies to both of the camera's entities, HD and SD.

To use a camera's stream in other tools, the **Vivint: Get stream URLs** action (`vivint.get_stream_urls`) returns the URL of each of its sources, and the source it streams from. Use the SD camera entity for the SD stream's URLs. The URLs hold your Vivint panel's credentials, so only admins can use this action: keep them private. This replaces the old **Log camera RTSP URLs** option.

```yaml
action: vivint.get_stream_urls
data:
  entity_id: camera.driveway
response_variable: streams
```

## 🎞️ Recordings

If your system has a Vivint DVR (Smart Drive), its continuous recordings appear in the **Media** browser under **Vivint recordings**. Pick a camera, a day, and an hour to play it back.

- Recordings are streamed from the DVR on your local network, so Home Assistant must be able to reach it.
- Only recordings stored on the DVR are shown. Event clips that Vivint stores in the cloud are not included.

To use recordings in automations and scripts, the **Vivint: Get recording** action (`vivint.get_recording`) returns the DVR segments a camera recorded between two times, up to 24 hours apart. Each segment has its start and end time and a URL that tools like ffmpeg can read without signing in, until the time given in `expires` (about 3 hours). The response also has a `playlist` URL covering all of them.

```yaml
action: vivint.get_recording
data:
  entity_id: camera.driveway
  start: "2026-12-06 12:00:00"
  end: "2026-12-06 13:00:00"
response_variable: recording
```

Times without a time zone are taken as Home Assistant's time zone. The URLs use Home Assistant's internal URL, never its external one. They need no sign-in until they expire, though, so anyone who has one can also use it through any other address your Home Assistant is reachable at: keep them private.

---

<!-- BEGIN AUTO-GENERATED FOOTER -->

## ❤️ Support Me

I maintain this Home Assistant integration in my spare time. If you find it useful, consider supporting development:

- 💜 [Sponsor me on GitHub](https://github.com/sponsors/natekspencer)
- ☕ [Buy me a coffee / beer](https://ko-fi.com/natekspencer)
- 💸 [PayPal (direct support)](https://www.paypal.com/paypalme/natekspencer)
- ⭐ [Star this project](https://github.com/natekspencer/ha-vivint)
- 📦 If you’d like to support in other ways, such as donating hardware for testing, feel free to [reach out to me](https://github.com/natekspencer)

If you don't already own a Vivint system, please consider using [my referral code (35fr23sv)](https://www.vivint.com/get?refCode=35fr23sv&v=200) and get a free Doorbell Camera Pro from Vivint (as well as a tip to me in appreciation)! You can also call (855) 747-7199 and mention referral code `35fr23sv`.

## 📈 Star History

[![Star History Chart](https://api.star-history.com/chart?repos=natekspencer/ha-vivint&type=date&legend=top-left)](https://www.star-history.com/?repos=natekspencer%2Fha-vivint)

<!-- END AUTO-GENERATED FOOTER -->
