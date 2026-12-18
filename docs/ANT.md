# ANT+ sensors

The local app (`justwatts serve`) pairs ANT+ power meters and heart rate straps through a USB ANT+
stick, next to the Bluetooth trainer. A common setup: the trainer in ERG over Bluetooth, cadence (and
optionally power) from the bike's power meter over ANT+, HR from an ANT+ or Bluetooth strap.

The web version (justwatts.com) and the desktop app do not have ANT+.

## What you need

- A Garmin or Dynastream ANT+ USB stick: **ANTUSB2** (USB id `0fcf:1008`) or **ANTUSB-m** (`0fcf:1009`).
  Older USB1 sticks (serial, CP210x) are not supported.
- The ANT+ extra:

  ```sh
  pip install -e ".[ant]"     # pyusb, libusb (bundled for Windows and macOS) and openant
  ```

  `openant` provides the ANT+ network key; it is not part of this repository.

## Setup by system

**Windows.** The stick needs a driver libusb can use. Plug it in and run `justwatts ant-check` (with the
server stopped). If it says the stick *cannot be opened*:

1. Close Garmin Express, Zwift and any other app that uses the stick.
2. Download [Zadig](https://zadig.akeo.ie), run it, Options > List All Devices.
3. Pick **ANT USBStick2** (or **ANT USB-m Stick**), choose **WinUSB**, press Replace Driver.
4. Unplug the stick, plug it back in, run `justwatts ant-check` again.

To give the stick back to Garmin Express or Zwift later: Device Manager > the ANT stick > Uninstall
device, tick "Delete the driver software for this device", then unplug and replug it.

**macOS.** Nothing to install beyond the extra.

**Linux.** Let your user open the stick (then replug it):

```sh
echo 'SUBSYSTEM=="usb", ATTRS{idVendor}=="0fcf", ATTRS{idProduct}=="100[89]", MODE="0666"' | sudo tee /etc/udev/rules.d/42-ant-usb.rules
sudo udevadm control --reload-rules
```

## Check the stick

```sh
justwatts ant-check            # stop `justwatts serve` first: only one program can have the stick
```

It finds the stick, lists the ANT+ power meters and heart rate straps it hears (turn the cranks, wear the
strap), then shows what the first power meter sends for ten seconds:

```
Searching for ANT+ power meters (6 s)...
  stick: ANTUSB-m, open
  found ant:11:12345:5  (device number 12345)
Searching for ANT+ heart rate straps (6 s)...
  found ant:120:4321:1  (device number 4321)
Listening to power meter 12345 for 10 s (pedal):
  page 0x10  power 182  cadence 88
```

## Pair and ride

1. `justwatts serve`, open the page.
2. **Devices > Power meter > Connect**: the list shows Bluetooth and ANT+ sensors, each tagged. Pick
   yours. The heart rate strap works the same way (**HR > Connect**).
3. **Settings > Sensors** shows every connected device and what it sends now (power, cadence, HR), with
   the reading in use ticked. Pick the source per reading:

   | Reading | Auto (the default) |
   |---|---|
   | Power | the trainer, else the power meter. ERG always holds the trainer's own power. |
   | Cadence | the power meter, else the trainer |
   | Heart rate | the strap, else the trainer (relayed) |

   If the source you picked goes quiet for 3 s (5 s for HR), the next one takes over and the ride screen
   says so under the tile; it switches back when yours returns.
4. Ride. Every second records the chosen power, cadence and HR, so History, the FIT and TCX files and the
   Garmin/Strava uploads carry them. The ride also keeps which device each reading came from
   (`sensors` in the ride file, and a `SENSORS` line in the event log).

Paired sensors are remembered in `devices.json` and reconnect when the server starts and whenever they
come back in range (or the stick is plugged back in).

**Which one is my power meter?** The scan names each device by maker once it has said who made it (a
connection remembers it), and lists a trainer's own ANT+ power broadcast last as "Trainer power ... (not a
power meter)": a KICKR sends one, with no cadence. Click a connected device to rename it.

**Battery**: open the device's Options panel. A low or critical battery also gets one warning.

**Calibrate** (Settings > Sensors): a zero offset for an ANT+ power meter. Unclip, cranks still, no foot
on the pedals, then press it. The answer (offset) shows as a message.

## How it works

- `server/justwatts/ant.py`: message framing and the data pages (Heart Rate; Bicycle Power page 0x10
  power-only, 0x12 crank torque, 0x01 calibration).
- `server/justwatts/antradio.py`: one thread owns the stick: channel 0 heart rate, 1 power meter, 2 search.
  It opens the stick only while a sensor is wanted and reopens after it is unplugged.
- `server/justwatts/devices.py`: each source keeps its own values; the hub picks one per reading.
- Power is averaged over the events since the last page (accumulated power / event count), so a missed
  broadcast does not skew it. Cadence comes from page 0x10, or from the crank torque page when 0x10 has
  none. An event count that stops moving for 2 s reads as 0 W and 0 rpm (coasting).

`JUSTWATTS_ANT=off` turns ANT+ off (the tests do).

## Troubleshooting

| Message | What to do |
|---|---|
| No ANT+ stick found | Plug it in (a USB extension cable near the bike helps range). |
| The stick is there but cannot be opened | Another app has it (Garmin Express, Zwift, a second `justwatts serve`), or on Windows it needs WinUSB (above). |
| No libusb found | `pip install libusb-package`, or install libusb from your package manager. |
| Power meter stays "connecting" | Turn the cranks: power meters sleep. A bike computer paired to it at the same time is fine (ANT+ broadcasts to any number of receivers). |
| Cadence shows "from trainer: power meter quiet" | The power meter stopped sending (asleep, out of range, flat battery). |

### Device debug log

`justwatts serve --debug-devices` (or `JUSTWATTS_DEBUG=devices`) writes every byte to and from the trainer,
sensors and ANT+ stick to `<data>/debug/devices-<time>.log`, with the server's own device messages in between:

```
2026-01-01T08:00:11.412 5123.402 OUT trainer:00:11:22:33:44:55 a026e005 429600    ERG 150 W to a KICKR
2026-01-01T08:00:11.470 5123.461 IN  trainer:00:11:22:33:44:55 a026e005 0142      the KICKR: done
2026-01-01T08:00:11.702 5123.693 IN  ant stick a40e4e011001ff5ac800c800...        a power meter page
2026-01-01T08:00:11.705 5123.695 --- trainer connected: Wahoo KICKR 1A2B (Wahoo control)
```

The files stay on this computer (the last 5, at most 50 MB each): nothing uploads, serves or copies them into
rides. Bluetooth addresses and device numbers are in them, so look before you send one to anyone.
