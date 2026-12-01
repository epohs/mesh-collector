# Mesh Collector

<!-- TODO(seam): one-line bold premise, in the shape of README.md:3. The collector's
     version of that sentence — it logs what the node hears to SQLite. -->

<!-- TODO(seam): what-it-is paragraphs. README.md:6 described the whole suite
     ("RxOnly consists of two main parts...") and needs a collector-first rewrite that
     mentions RxOnly and Mesh Console as optional consumers of this database.
     README.md:8's first sentence (lightweight, low-dependency, security focused)
     applies here; the rest of that line was about the web layer and moved to RxOnly. -->

This project is built for personal use and experimentation, prioritizing clarity, safety, and ease of maintenance over features.

<!-- TODO(seam): the archiving half of the private-channel/DM warning at README.md:20.
     The publishing half stayed with RxOnly. This one is about choosing to store DMs
     at all. -->


## Installation & Getting Started

### Setup Script (recommended)

[`scripts/mesh_setup.py`](scripts/mesh_setup.py) sets up MeshSuite on this machine. It clones the collector, mesh-link and the readers you pick, installs their packages, and writes each project's `config.json`. On a Linux machine it can also render a deploy guide: systemd units and an nginx file filled in for this install, with the steps to install them. Run it again and it's a menu: add a component, change settings, render the deploy guide, or check the setup.

It needs [uv](https://docs.astral.sh/uv/) and git. uv brings the Python and libraries the script runs on.

**From nothing**, in the folder MeshSuite should go in:

```
uv run https://raw.githubusercontent.com/epohs/mesh-collector/main/scripts/mesh_setup.py
```

**From a clone of the collector:**

```
git clone https://github.com/epohs/mesh-collector.git
cd mesh-collector
uv run scripts/mesh_setup.py
```

How it works:

- **It asks everything first**, shows the whole plan, and changes nothing until you say Go ahead. Esc goes back a question. `--dry-run` stops at the plan.
- **Each project gets its own folder, side by side, unless you choose otherwise.** Any of them can go somewhere else, and the deploy guide and the commands it suggests use the paths you chose. The collector and console look for mesh-link at `../mesh-link`, so when mesh-link lives elsewhere, setup puts a symlink there.
- **It writes only what differs from each project's defaults**, and leaves settings it doesn't ask about as they are. Anything it replaces is backed up first, in `~/.local/state/mesh-setup/backups/`, beside a log of each run.
- **A run that stops partway is finished by running it again.** What's done is skipped, and nothing is left half-written.
- **It never writes to `/etc`, runs `systemctl` or `sudo`, or edits a file git tracks.** Packages install from each project's `uv.lock` as committed. The deploy guide, in `scripts/deploy-guide/README.md`, has the install steps for you to run.
- **`--check` is read-only.** It looks over the checkouts, configs and permissions, and offers to see whether your node answers. `--help` lists the other options.

After setup, the last lines say what to run next: the commands to start each part, or the deploy guide.

---

### Manual setup

This project uses [uv](https://docs.astral.sh/uv/) for Python dependency management and virtual environments.

#### Prerequisites
- Python 3.13 or newer
- `uv` installed globally
- A Meshtastic-compatible node (for live data collection)

### Clone the repository

```
git clone https://github.com/epohs/mesh-collector.git
cd mesh-collector
```

### Create the virtual environment


Each project in this suite uses its own virtual environment.

```
# Create environment
uv init
# Install dependencies
uv sync
```

### Customize your `mesh_collector/config.json` file

Copy the [`mesh_collector/config-sample.json`](/mesh_collector/config-sample.json) file and create a new `config.json` file. I think the values are fairly self-explanatory with one exception.

All config options are documented in [`config.py`](/mesh_collector/config.py).

##### Local development on macOS

Everything above assumes the Raspberry Pi, which is where this actually runs. If you are developing on a Mac, `/dev/serial/by-id/` will not be there — it is a Linux `udev` feature, and macOS has no equivalent. Your device shows up directly in `/dev` instead, so run `ls /dev/cu.usbmodem*` and use what you find, something like `“SERIAL_PORT”: “/dev/cu.usbmodem101”,`.

Use the `cu.` name and not the `tty.` one beside it. They are the same device, but opening the `tty.` form blocks waiting for carrier detect, and the collector will simply hang at startup with no error to explain itself.

The port number is assigned when the device is plugged in and is not stable across reboots or a different USB port, so expect to update it occasionally. That is a good reason to keep macOS a development-only arrangement and leave deployment on the Pi, where `by-id` gives you a name that does not move.

#### How the collector reaches your node

`CONNECTION_MODE` chooses one of three, and it is `serial` unless you say otherwise. Only the settings for the mode you pick are read, so the other two can stay at whatever the sample has in them.

#### Serial — a node on USB (default)

The setting `SERIAL_PORT` in the example uses the device name for maximum compatibility, but this could be unreliable. For more reliable connectivity to your Meshtastic device, first ensure that it is connected to the host computer, then run: `ls -l /dev/serial/by-id/`

You should see something like: `usb-RAKwireless_WisCore_RAK4631_Board_1X2X3X4X5X6X-if00 -> ../../ttyACM0`

Use that value in your own `config.json` using `“SERIAL_PORT”: “/dev/serial/by-id/YOUR_DEVICE_ID”,` instead of the `/dev/DEVICE_NAME` that I have in my example.

#### TCP — a node running `meshtasticd`

Set `CONNECTION_MODE` to `tcp` and point `TCP_HOST` and `TCP_PORT` at the daemon; `localhost` and `4403` are its defaults, which is what you want when `meshtasticd` runs on the same machine as the collector. Nothing needs to be in `/dev` and no group membership is involved.

`meshtasticd` serves one client at a time, exactly as a serial port does, so the same rule applies: while this collector is attached, nothing else can be.

If both run on the same host under systemd, give the collector unit `After=meshtasticd.service`. Without it a reboot can start the collector against a daemon that has not bound its port yet, which costs a restart cycle every boot.

#### BLE — a node over Bluetooth

Set `CONNECTION_MODE` to `ble` and `BLE_ADDRESS` to the node's address or its advertised name. `meshtastic --ble-scan` lists what is in range. .

Pair the host with the node before the first run. The collector cannot answer a PIN prompt, and an unpaired node fails with the library's own message about the `bluetooth` group and the PIN. On Linux the user running the collector has to be able to reach BlueZ over D-Bus. Debian 13 and Raspberry Pi OS on it allow every local user by default, so no group change is needed there; if `bluetoothctl show` fails for that user, adding them to `bluetooth` is the fix.

On Linux, pair with `bluetoothctl`: `agent KeyboardOnly`, `default-agent`, then `scan le`. Leave the scan running until the node appears, and run `pair <address>` in that same session, because BlueZ forgets a scanned device within seconds of the scan stopping. Then `trust <address>` and `disconnect <address>`, so the node is free for the collector.

If `bluetoothctl show` reports `PowerState: off-blocked`, an rfkill block has switched the adapter off, and it comes back on every boot. `sudo rfkill unblock bluetooth` lifts it; where the `rfkill` command isn't installed, `echo 0 | sudo tee /sys/class/rfkill/rfkill0/soft` does the same.

**A node serves either serial or BLE, not both.**

#### When a BLE link drops

BLE drops and comes back — someone carries the node out of range, the firmware reboots, the host's Bluetooth cycles — and unlike the other two transports the library neither reports it nor recovers from it. `BLEInterface` has no reconnect at all, and a dropped link publishes no event, so a collector left to itself sits there alive and archiving nothing.

So the collector supervises the link itself, and attempts to reconnect when it can.

**Packets that arrived while the link was down are gone**. The missing time period while BLE was down is noted with a single line in the journal.

On Linux, a collector that exits without closing its link (a crash, a forced stop, or the restart after a node swap) leaves BlueZ still connected to the node, and a connected node stops advertising, so the next collector can't find it. Before every connect, the collector asks BlueZ whether it is still holding the node and disconnects it if so, logging a warning when it does.

#### Moving the archive to a different node

When the collector connects to a node other than the one the archive belongs to, it logs `Device swap detected`, records the new node, and restarts itself once. Direct messages are shown for the archive's current node, so the old node's DMs drop out of the readers; the rows stay in the archive.

**The archive keys channels by slot, not by name.** Before the swap, make sure the new node has the same channels in the same slots as the old one. If a slot holds a different channel, every message already archived in that slot is relabeled with the new name, and the collector logs a warning naming both.

#### Watching for a link that goes quiet

`LIVENESS_TIMEOUT` is off (`0`) by default and can stay that way for serial, where a disconnect is noticed immediately. It is there for TCP over a network that can disappear without closing the socket: after that many seconds of hearing nothing at all, the collector sends a heartbeat, and a failure exits so the service manager restarts it. The library eventually notices such a link on its own — this only makes it prompt.

It is not BLE's drop detector and does not need to be switched on for BLE — the supervision above is always on, costs nothing, and cannot mistake a quiet mesh for a dead link the way a silence timer can. On BLE a failed probe feeds the reconnect above rather than exiting.




### Running the Collector script

The collector script connects to the Meshtastic node and stores received packets in SQLite.

```
source .venv/bin/activate
python scripts/run_collector.py
```

The database will be created and migrated automatically if needed. Nodes and messages will be written to the database as long as this script is running.

> [!WARNING]
> If you enable `ALLOW_DESTRUCTIVE_REBUILD` and pull the repo and the database schema ([`schema.sql`](/mesh_collector/db/schema.sql)) version changes your database will be dropped and recreated, wiping all existing data. A timestamped backup of the database is written beside it before any table is dropped.


### Transmitting (optional, off by default)

The collector is the node's attached client, so it is also the only thing that can send — over serial and over TCP that is because the node accepts one client at a time, and over BLE because it is the client that is there. It does not do that unless you ask it to, and asking takes two separate steps — a collector that skips either one is receive-only, exactly as it was before this existed.

First install it with the transmit extra, which pulls in [Mesh Link](https://github.com/epohs/mesh-link):

```
uv sync --extra tx
```

Then set `ENABLE_TX` to true in your `config.json`. On startup the collector opens a Unix socket and listens on it; [Mesh Console](https://github.com/epohs/mesh-console) is what talks to it. Without the extra, `ENABLE_TX` has nothing to switch on and the collector says so and stops, rather than starting up quietly unable to send.

> [!WARNING]
> **The socket's file permissions are the entire authorization model.** Anyone who can write to it can transmit on your radio, under your node's identity. It is created mode `0600` and owned by the user the collector runs as, and there is no second check behind that — no password, no token. Do not loosen those permissions to make something else work.

`CONTROL_SOCKET_PATH` decides where it lives. Left empty it uses `$XDG_RUNTIME_DIR/mesh-collector/control.sock`, or the per-user temporary directory on a Mac. Under `systemd`, use `RuntimeDirectory=mesh-collector` and point it at `/run/mesh-collector/control.sock` — see [the unit example](/deploy/mesh-collector.service.example), which also explains why `PrivateTmp=true` and a socket in `/tmp` do not mix.

Messages the collector sends are written to the archive by the send path itself, because nothing else can see them: LoRa is half-duplex so the radio never hears itself, and the firmware drops the rebroadcast of a packet this node originated. They are stored with `from_node` set to your own node, which is how a reader tells them apart from everything received.


## One Real Use Case

<!-- TODO(seam): README.md:103-115 was one continuous narrative that ran straight through
     the boundary — Pi, USB cable, two systemd services, nginx, Let's Encrypt, Cloudflare.
     The collector half is below. README.md:107 ties the deploy directory to both projects
     and needs splitting; README.md:111's "two systemd services" is now one per project. -->

On my local network, this project runs on a [Raspberry Pi](https://www.raspberrypi.com/). My Meshtastic device connects to the Pi over Bluetooth, so it can sit where its antenna works best rather than next to the Pi. The Pi is responsible for both collecting data from the node and for serving the web dashboard.

<!-- TODO(seam): the last clause of the line above ("and for serving the web dashboard")
     is only true if RxOnly is also installed. -->


## Helpful commands

- `journalctl -u mesh-collector -f` View the logs output by the collector process (Assuming you have it running as a `systemd` daemon).

- `sudo systemctl restart mesh-collector` Restart the collector script.


Licensed under the GNU AGPL-3.0
Copyright (c) 2026 epohs
