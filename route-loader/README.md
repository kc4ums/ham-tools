# Route Loader

A touchscreen box for the car: pick a saved repeater route and write it to a
**Kenwood TM-271A** or a **Baofeng UV-82HP** over the programming cable. It runs on a
BeagleBone with Debian 12 and uses CHIRP's own drivers to talk to the radio.

## What you need

- BeagleBone Black (or similar) running the **Debian 12** image. CHIRP needs Python 3.10+, so Debian 11 images won't work.
- A touchscreen. An LCD cape or an HDMI/USB touch display both work; the layout is made for 800×480 and scales up.
- The programming cable you already use with CHIRP or RT Systems, plugged into a BeagleBone USB port:
  the TM-271A's mic-jack cable, or for the UV-82HP a Kenwood-style two-pin (K1) USB cable.

## Install

On the BeagleBone:

```bash
git clone https://github.com/kc4ums/ham-tools.git
cd ham-tools/route-loader
sudo ./install.sh                 # or: sudo ./install.sh debian --no-desktop
```

The installer:

- installs X, Tk and CHIRP (from CHIRP's GitHub source) into `/opt/route-loader`
- copies the repo's `chirp-files/*.csv` into `~/routes`
- lets the app use the serial cable and power off the board
- starts the app full-screen at boot (`route-loader.service`)

If the image has a desktop login, add `--no-desktop` so the app gets the screen to itself.
Re-run the installer to update the app or CHIRP. Your routes folder is never overwritten.

## Using it

1. Turn the radio on and plug in the cable.
2. Check the radio button at the bottom (**📻 Radio: TM-271A** / **UV-82HP**). Tap it to switch. The choice is remembered.
3. Tap a route. The right side lists every channel that will be written: channel number, frequency, offset, name and tone.
4. **Clear other channels** (on by default) erases radio channels the route doesn't use, so old routes don't linger. Tap it to keep them instead.
5. Tap **Send to radio**. On the TM-271A a route of about 50 channels takes around 35 seconds; channels that already match are skipped, so re-sending is quick. The UV-82HP always takes about 30 seconds (see below).

Use **Power off** before pulling power from the BeagleBone.

## Console version

No touchscreen, or logged in over SSH? Type:

```bash
route-loader
```

You get a numbered list of routes. Type a number to see its channels, then `y` to send it.
`m` switches between the TM-271A and the UV-82HP, `c` turns **Clear other channels** on or off, `r` rescans for routes (after plugging in a USB
stick), and `q` quits. Ctrl+C while sending stops after the current channel.

`route-loader --simulate` tries it with a pretend radio, and `--no-color` turns off colors.
Running `route_loader.py` with no X display also falls back to the console menu.

## Routes

Any CHIRP CSV or RT Systems TM-271 CSV export works. Channel numbers in the file become
channel numbers in the radio. The app looks in:

- `~/routes` on the BeagleBone (copy files with `scp *.csv debian@beaglebone.local:routes/`)
- a USB stick: files at the top level or in a `routes` folder. Tap **Rescan routes** after plugging it in.

When a folder has both `name.csv` and `name_chirp.csv`, only `name.csv` is listed.

## Radio limits

The TM-271A stores either **100 channels with names** or **200 without**. CHIRP detects which
mode the radio is in. In the usual named mode, a route must fit in channels 0–99. The app flags
anything that won't fit, and anything outside 137–174 MHz, before you send.

The UV-82HP has **128 channels (0–127)**, covers 136–174 and 400–520 MHz, and allows
**7-character names**, so `S146.415` shows as `S146.41` on the radio. Channels go in at High power.

## UV-82HP: how sending works

The UV-82HP can't be written one channel at a time. Each send:

1. reads the whole radio (about 5 seconds),
2. saves that read as a backup image in `~/.route_loader/backups/uv82hp-<date>-<time>.img`,
3. changes only the channels, so the radio's own settings and calibration are kept,
4. writes the radio back (about 25 seconds). If every channel already matches, it skips this.

Cancel works while it's reading; once writing starts it finishes. If a write is interrupted,
turn the radio off and on and send again. To put the radio back exactly as it was, open
the backup `.img` in CHIRP and upload it.

Before sending: radio on, volume up, on a quiet channel, and the two-pin plug pushed all the way in.
A Baofeng plug that is only part way in is the usual cause of "Radio did not respond".

The app checks that the radio's firmware is a UV-82HP's before writing. A plain UV-82
(different firmware) is refused. If your UV-82HP is refused anyway, `--force-model` skips the check.

## From the shell

```bash
cd /opt/route-loader
venv/bin/python route_loader.py --list   --routes ~/routes
venv/bin/python route_loader.py --check  ~/routes/tifton_to_jekyll_island_to_flagler_beach_2m.csv
venv/bin/python route_loader.py --upload ~/routes/tifton_to_jekyll_island_to_flagler_beach_2m.csv --port /dev/ttyUSB0
venv/bin/python route_loader.py --radio uv82hp --upload ~/routes/tifton_100mi_2m.csv
```

`--radio tm271|uv82hp` picks the radio and remembers it for next time (also for the touchscreen).
Without it, the last radio used is picked, else `$ROUTE_RADIO`, else the TM-271A.

It also runs on Windows with CHIRP installed (`python route_loader.py --console --routes ..\chirp-files`);
the cable shows up as a `COM` port.

`--simulate` swaps in a fake radio, so you can try the app on any PC with CHIRP installed
(`pip install https://github.com/kk7ds/chirp/archive/refs/heads/master.tar.gz`).

## Troubleshooting

| Problem | Fix |
|---|---|
| "No programming cable" | Check `ls /dev/ttyUSB* /dev/ttyACM*`. Use `--port` in `/opt/route-loader/kiosk.sh` for an unusual device name. |
| "Could not talk to the radio" | Radio on and not in a menu; cable seated in the radio's jack. Run `--upload` with `--debug` to see the serial traffic. |
| UV-82HP: "Radio did not respond" | Push the two-pin plug in harder, turn the volume up, and try again. Cheap cables with a fake Prolific chip often fail on Windows; on Linux they're fine. |
| UV-82HP: "firmware … is not a Baofeng UV-82HP" | It's a different Baofeng model. Use `--force-model` only if you're sure it's a UV-82HP. |
| Touch is offset or mirrored | `DISPLAY=:0 xinput_calibrator` as the app user, then save its output to `/etc/X11/xorg.conf.d/99-calibration.conf`. |
| Blank screen | `journalctl -u route-loader -f`. An LCD cape needs its overlay enabled in `/boot/uEnv.txt` first. |
| "N rows could not be read" | That CSV has rows CHIRP rejects (older files from before the tone fix). Regenerate the route. |
