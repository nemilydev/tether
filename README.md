# Tether

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/docs/faq/custom_repositories/)
[![Validate](https://github.com/nemilydev/tether/actions/workflows/validate.yml/badge.svg)](https://github.com/nemilydev/tether/actions/workflows/validate.yml)
[![Version](https://img.shields.io/github/v/release/nemilydev/tether)](https://github.com/nemilydev/tether/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/nemilydev/tether/total?style=for-the-badge)](https://github.com/nemilydev/tether/releases)
[![License](https://img.shields.io/badge/license-MIT-green)](https://github.com/nemilydev/tether?tab=MIT-1-ov-file)

A Home Assistant integration for controlling Lovense toys, directly over your local network, through the Lovense Socket API, or through the Lovense Standard API.

Tether creates entities from each toy's reported capabilities: actuator lights and sliders, a preset selector, a stop button, and connectivity and battery diagnostics. Toys you connect in Lovense Remote later appear in Home Assistant automatically, without reloading the integration.

## Requirements

- Home Assistant **2025.2.0** or newer.
- The **Lovense Remote** app (mobile or PC) with your toys connected.
- For a local connection: Home Assistant and Lovense Remote on a network that allows device-to-device HTTP.
- For the Socket API: a Lovense developer account. Home Assistant does not need to be reachable from the internet.
- For the Standard API: a Lovense developer account and a callback URL that Lovense Remote can reach (see below).

## Installation

### HACS (recommended)

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=nemilydev&repository=tether&category=integration)

1. Select the button above, or in HACS open the menu ⋮ → **Custom repositories** and add `https://github.com/nemilydev/tether` with type **Integration**.
2. Download **Tether**.
3. Restart Home Assistant.

### Manual

1. Download `tether.zip` from the latest [release](https://github.com/nemilydev/tether/releases/latest).
2. Extract it into `custom_components/tether` in your Home Assistant configuration directory, so that `custom_components/tether/manifest.json` exists.
3. Restart Home Assistant.

### Add the integration

[![Open your Home Assistant instance and start setting up Tether.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=tether)

Or go to **Settings → Devices & services → Add integration** and search for **Tether**. You can add several Tether entries, for example one per phone or Lovense account.

## Connection types

### Direct local connection (recommended)

Commands go straight from Home Assistant to Lovense Remote on your network; no Lovense server is involved.

1. In Lovense Remote, open the **Toy** tab (mobile) or settings (PC), open **Game Mode** and turn on **Enable LAN**.
2. Note the IP address and port it shows. The HTTP port is usually `20010`.
3. In Tether, choose **Direct local connection** and enter that address, for example `192.168.1.50`, and port.
4. Leave **Use HTTPS** off unless you use Lovense Remote's HTTPS port (usually `30010`). Certificate verification can be turned off for its self-signed certificate.

Tether sends a test request before creating the entry, so a wrong address is reported immediately. Give the phone or PC a fixed IP address (DHCP reservation) so the address does not change. If it does change, use **Reconfigure** on the integration entry.

### Lovense Socket API (no internet exposure)

Use this when Home Assistant cannot reach Lovense Remote directly and you don't want to expose Home Assistant to the internet. Home Assistant opens an outgoing connection to Lovense's servers, and Lovense pushes toy and battery updates over it, so no callback URL is needed.

1. In the [Lovense Developer Dashboard](https://www.lovense.com/user/developer/info), copy your **developer token** and note your **website name** exactly as the dashboard shows it.
2. In Tether, choose **Lovense Socket API** and enter the developer token, the website name, a user ID of your choice (for example `home-assistant`) and a display name.
3. Tether shows the pairing QR code. Scan it with the Lovense Remote mobile app, then select **Submit**. QR codes expire after 4 hours. If Lovense Remote is closed right now, tick **Continue without waiting for Lovense Remote**; the toys appear once it connects.

If you end the link to Home Assistant in Lovense Remote, Lovense stops delivering commands until the app scans a QR code again. Lovense documents no way to restore an ended link without that scan. Tether notices this: the toys become unavailable and a notification shows a new pairing QR code. Scan it with Lovense Remote and the toys come back; the notification closes on its own. Tether remembers an ended link when Home Assistant restarts and shows a new code. You can also show a new code at any time with **Show pairing QR code** on the Lovense Remote device.

A Home Assistant restart, a network outage or the phone going offline does not end the link, so Tether reconnects on its own without a new scan.

Commands go straight to Lovense Remote when Home Assistant is on the same network as the app, and through Lovense's servers otherwise. Lovense does not report whether a command sent through its servers reached the toy. After a failed attempt to reach the app on the local network, Tether sends commands through Lovense for the next 5 minutes, so they are not held up waiting for the local network to time out.

Tether builds controls from each toy's reported functions. The Socket API reports only the toy type, so when Lovense Remote isn't reachable on your network, Tether picks controls from the type (for example rotation for Nora and the pump for Max) and offers vibration for other toys.

### Lovense Standard API

Use this when Home Assistant cannot reach Lovense Remote directly, or to use Lovense's pairing flow.

1. In the [Lovense Developer Dashboard](https://www.lovense.com/user/developer/info), copy your **developer token**.
2. Set the dashboard's **Callback URL** to your Home Assistant address followed by `/api/tether/callback`, for example:

   ```
   https://ha.example.com/api/tether/callback
   ```

   Lovense Remote must be able to reach this URL. Use a secure remote-access method such as Home Assistant Cloud (Nabu Casa), a Cloudflare Tunnel or Tailscale. **Do not expose Home Assistant through an unprotected port forward.**
3. In Tether, choose **Lovense Standard API** and enter the developer token, a user ID of your choice (for example `home-assistant`), a display name, and the same callback URL.
4. Tether shows the pairing QR code. Scan it with the Lovense Remote mobile app, or enter the shown code in Lovense Remote for PC, then select **Submit**. QR codes expire after 4 hours.

Tether waits for Lovense Remote's pairing callback so it can confirm the link and remember the app's address across restarts. If your callback URL is not reachable yet, tick **Continue without waiting for the callback**; Tether then reads toys and sends commands through the Lovense cloud API until the first callback arrives.

#### Callback security

The callback endpoint does not use Home Assistant authentication, because Lovense Remote cannot send Home Assistant credentials. Instead, every callback must contain the user ID and a random secret token that Tether generated for that entry during pairing. Unknown or ambiguous credentials are rejected with HTTP 401; aborted pairing flows no longer accept callbacks. Callbacks must be JSON objects no larger than 1 MiB, and the reported address must be a `*.lovense.club` host with integer ports from 1 to 65535. Toy snapshots must be mappings of toy IDs to objects (optionally JSON-encoded); empty mappings are accepted.

## Entities

Each toy becomes a device linked to its Tether entry, with entities for the functions it reports:

| Platform | Entity | Created when | Range |
|---|---|---|---|
| Light | Vibration | Toy reports Vibrate or any of Vibrate 1–3 (drives every motor) | Brightness 0–100%, effects: pulse, wave, fireworks, earthquake |
| Light | Pump | Toy has a pump (Max 2) | 0–3 |
| Light | Stroke | Toy strokes and stroke controls include lights | Thrusting speed 0–20 |
| Number | Vibrate, Vibrate 1–3, Rotate, Thrusting, Fingering, Suction, Oscillate | Toy reports the function | 0–20 |
| Number | Pump level, Depth | Toy reports the function | 0–3 |
| Number | Stroke range start, Stroke range end | Toy strokes and stroke controls include numbers | 0–100; the range always spans at least 20 and takes effect while the toy is thrusting |
| Number | Position | Solace Pro, or toys reporting the Position function | 0–100 |
| Select | Preset | Always | pulse, wave, fireworks, earthquake |
| Button | Stop | Always | Stops every actuator on the toy |
| Binary sensor | Connectivity (diagnostic) | Always | Whether the toy is connected to Lovense Remote |
| Sensor | Battery (diagnostic) | Toy reports a battery level | 0–100% |

Control entities become unavailable while their toy is disconnected.

Lights, numbers and the preset selector show what Tether last told the toy to do, so they stay in step with each other, with services and with the Stop button. Timed commands (`time_sec`), patterns and changes made in the Lovense Remote app are not tracked: after those, the controls show the actuator as off.

Toys you remove from Lovense Remote keep their device in Home Assistant. Delete it from the device page (⋮ → **Delete**); a toy that is still listed in Lovense Remote cannot be deleted, since it would come straight back.

## Dashboard cards

The [`dashboard`](dashboard) folder has a ready-made card for each of three toys. They use only Home Assistant's own card types, so there is nothing extra to install. Each card has battery and connectivity status, a stop button, the preset selector and the controls below.

| Toy | File | Controls |
|---|---|---|
| Diamo | [`diamo.yaml`](dashboard/diamo.yaml) | Vibration on/off and level |
| Max 2 | [`max_2.yaml`](dashboard/max_2.yaml) | Vibration and pump, each on/off and level |
| Solace Pro | [`solace_pro.yaml`](dashboard/solace_pro.yaml) | Thrusting on/off and speed, position |

1. Open a dashboard, select **Edit dashboard → Add card**, and choose **Manual**. In newer versions it is at the bottom of the **By card** tab.
2. Paste the whole contents of one file.
3. Replace every entity ID with your own, then save.

The entity IDs in the files come from one real installation, including the `_2` and `_3` endings Home Assistant added there. Yours will differ. Look them up in **Developer Tools → States** rather than working them out from the toy's name.

If your installation has no entity for one of the controls, delete that part of the card. This can happen to the Diamo's vibration level: with the Socket API, it only exists once Home Assistant has reached Lovense Remote on your network. You can still set the level from the vibration light's brightness.

## Options

Open **Settings → Devices & services → Tether → Configure** to change:

| Option | Default | Description |
|---|---|---|
| Polling interval | 30 s | How often toy state is read (5–3600 s). |
| Default command duration | 0 s | Duration for commands that do not set one; `0` runs until stopped, otherwise at least 2 s. |
| Verify TLS certificates | Off for local, on for the Socket and Standard APIs | Verify HTTPS certificates when talking to Lovense Remote. |
| Stroke controls | Lights | Expose stroking toys as lights, numbers, or both. |

## Services

All services target Tether entities or devices, so one call can command several toys.

### `tether.send_function`

Send one or more actuator actions.

| Field | Required | Description |
|---|---|---|
| `action` | Yes | Comma-separated actions, for example `Vibrate:10,Rotate:5`. Levels are 0–20 (Pump and Depth 0–3). `Stroke:20-80` sets a stroke range and must be combined with `Thrusting`. `Stop` stops everything. |
| `time_sec` | No | Duration in seconds: `0` runs until stopped, otherwise 2–3600. Defaults to the option above. |
| `loop_running_sec` | No | Seconds to run in each loop cycle (`0` or at least 2). |
| `loop_pause_sec` | No | Seconds to pause in each loop cycle (`0` or at least 2). |
| `stop_previous` | No | Stop actuators not mentioned in this action (default `false`). |

### `tether.play_preset`

| Field | Required | Description |
|---|---|---|
| `name` | Yes | `pulse`, `wave`, `fireworks` or `earthquake`. |
| `time_sec` | No | Duration in seconds: `0` runs until stopped, otherwise 2–3600. |

### `tether.play_pattern`

| Field | Required | Description |
|---|---|---|
| `pattern` | Yes | Semicolon-separated strengths 0–20, up to 50 steps, for example `4;8;12;16;20`. |
| `functions` | No | Functions the pattern drives: `v` vibrate, `r` rotate, `p` pump, `t` thrusting, `f` fingering, `s` suction, `d` depth, `o` oscillate (default `v`). |
| `interval` | No | Milliseconds per step, 101–5000 (default `1000`). |
| `time_sec` | No | Duration in seconds: `0` runs until stopped, otherwise 2–3600. |
| `loop_running_sec` / `loop_pause_sec` | No | Loop timing in seconds (`0` or at least 2). Lovense documents looping only for functions, so it may have no effect on patterns. |

### `tether.ramp`

Climb to a peak vibration, hold it, then decay to zero. If the ramp is interrupted, for example because its automation is stopped, vibration is stopped rather than left running. Any other command to the toy ends the ramp: Stop, `stop_all` and turning the light off stop it, a slider or light change takes over at the new level, and a new ramp replaces the old one.

| Field | Required | Description |
|---|---|---|
| `peak` | No | Peak vibration 1–20 (default `20`). |
| `climb` / `hold` / `decay` | No | Seconds for each phase, 0–300 (default `30` each). |
| `wait` | No | Keep the action running until the ramp ends (default `true`). Set `false` to start the ramp in the background so a script or automation continues right away; stopping the automation then no longer ends the ramp (Stop, another command or unloading the entry still do), and failures are only logged. |

### `tether.stop_all`

Immediately stop every actuator on the targeted toys. Every toy is sent the stop even if another one fails; failures are reported afterwards.

### Example

```yaml
action: tether.ramp
target:
  entity_id: light.my_lush_vibration
data:
  peak: 16
  climb: 60
  hold: 120
  decay: 60
```

## Supported devices

Any toy that Lovense Remote lists, including Lush, Edge, Nora, Domi, Max (including Max 2's pump) and Solace / Solace Pro. Entities are based on the functions each toy reports rather than a fixed model list.

## Troubleshooting

- **"Failed to connect" during local setup.** Check that Game Mode → Enable LAN is on, that the IP and port match what Lovense Remote shows, and that the phone is awake and on the same network as Home Assistant. Some guest Wi-Fi networks block device-to-device traffic.
- **"Lovense rejected the developer token, website name or user ID" during Socket API setup.** Copy the developer token again, and enter the website name exactly as the Lovense Developer Dashboard shows it, including capitals and spaces.
- **Toys are unavailable after Home Assistant starts.** Tether keeps polling when Lovense Remote cannot be reached at startup. Open Lovense Remote and check the network connection; toys become available when it responds again. Other API errors can still cause setup to retry and are reported in the integration settings.
- **Pairing never completes.** Open `https://<your-callback-host>/api/tether/callback` from your phone's mobile data. A `405 Method Not Allowed` response means the URL is reachable. Make sure the dashboard callback URL matches the one entered in Tether exactly.
- **Logs show "Rejected Lovense callback with unknown credentials".** The callback came from a QR code of a removed or reconfigured entry. Pair again with the current QR code. To keep the log readable, this warning appears at most every five minutes, with a count of the requests rejected in between.
- **Toys are unavailable.** The toy is disconnected from Lovense Remote, or Lovense Remote is closed. The Connectivity sensor shows the toy's state.
- **Reporting an issue.** Download diagnostics from the integration's menu and attach them to an [issue](https://github.com/nemilydev/tether/issues). Diagnostics include the actuator levels and preset Tether assumes each toy is running, and redact tokens, user IDs, callback URLs, addresses and toy identifiers.

## Development

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements_test.txt
pytest
```

The [Validate workflow](.github/workflows/validate.yml) runs hassfest, HACS validation and the test suite on every push and pull request, against both the latest Home Assistant and the oldest supported release (2025.2). To run the suite against that release locally, use Python 3.13 and `requirements_test_min.txt`.

### Publishing a release

Update the version in `custom_components/tether/manifest.json`, then publish a
GitHub release with the matching tag (for example `v1.0.5`). The
[Release workflow](.github/workflows/release.yml) packages the integration files
at the ZIP root and uploads `tether.zip` to that release. It fails without
uploading anything if the tag, minus a leading `v`, differs from the manifest
version. Keep this asset name
aligned with `filename` in `hacs.json` so HACS installs the counted asset.

## Origin

Tether began as a fork of [Jacid23's lovense_api](https://github.com/Jacid23/lovense_api) — thank you for the foundation. It has since become its own integration with a new domain, a rewritten coordinator, local LAN support, pump support, pattern and ramp services, and capability-based entities. `lovense_api` config entries do not migrate; remove the old entry and add Tether.

## License

MIT — see [LICENSE](LICENSE). Contains code originally from [Jacid23/lovense_api](https://github.com/Jacid23/lovense_api), also MIT.
