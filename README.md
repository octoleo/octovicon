# Conky Victron Dashboard

Conky Victron Dashboard is a small Python monitor for a Victron Venus OS / GX device. It connects to the GX device through HTTPS-authenticated MQTT over WebSocket and writes dashboard-ready files for Conky or any other local renderer.

Normal output is intentionally clean:

```text
~/.cache/victron/status.json
~/.cache/victron/conky.txt
```

Raw diagnostics are optional and separate:

```text
~/.cache/victron/raw.json
```

The raw file is only written when the Python monitor is started with `--raw-output`.

## Repository layout

Recommended layout:

```text
.
├── README.md
├── install.sh
├── src/
│   └── conky.py
└── systemd/
    └── victron-conky-data.service
```

The installer accepts the Python source from any of these locations:

```text
src/conky.py
source/conky.py
conky.py
```

It installs the runtime copy to:

```text
~/.config/victron/conky.py
```

The systemd user service is installed to:

```text
~/.config/systemd/user/victron-conky-data.service
```

## Requirements

Install the Python MQTT dependency:

```bash
sudo apt update
sudo apt install -y python3-paho-mqtt
```

The monitor runs as a user service, not as root. It writes into the current user's home directory.

## Install

From the repository root:

```bash
chmod +x install.sh
./install.sh install --host 192.168.30.5
```

You can use a hostname instead of an IP address:

```bash
./install.sh install --host cerbo.local
```

The installer does not start the service. It only:

1. Copies `src/conky.py` into `~/.config/victron/conky.py`.
2. Writes `~/.config/victron/victron.env` with the configured GX host.
3. Writes the user systemd unit into `~/.config/systemd/user/`.
4. Runs `systemctl --user daemon-reload` when the user systemd bus is available.

To install and enable the service for future user-session starts, without starting it now:

```bash
./install.sh install --host 192.168.30.5 --enable
```

## Configure or change the GX host

The GX host is stored in:

```text
~/.config/victron/victron.env
```

Update it with:

```bash
./install.sh configure --host 192.168.30.5
```

The host must be only the IP address or hostname. Do not include `https://`, a path, or a port.

## First authentication

The Python monitor asks for the normal GX password the first time it runs. A systemd service cannot reliably answer that password prompt, so authenticate once in the foreground:

```bash
./install.sh run
```

After the password is accepted and data starts writing, press `Ctrl+C` to stop the foreground run.

The saved Venus session is stored in:

```text
~/.cache/victron/auth.json
```

That file is private to your user and is written with restrictive permissions. The service reuses it on later starts.

To force a new login later:

```bash
~/.config/victron/conky.py --host 192.168.30.5 --reset-auth
```

## Start, stop, enable, and status

Start the service explicitly:

```bash
./install.sh start
```

Enable the service for future user-session starts:

```bash
./install.sh enable
```

Stop it:

```bash
./install.sh stop
```

Restart it:

```bash
./install.sh restart
```

Check everything:

```bash
./install.sh status
```

Follow logs:

```bash
./install.sh logs
```

## Conky usage

Use the generated key-value file from Conky:

```text
${execi 2 cat ~/.cache/victron/conky.txt}
```

The Python monitor writes `conky.txt` atomically so Conky does not read a half-written file.

## Dashboard JSON

The main structured dashboard file is:

```text
~/.cache/victron/status.json
```

It contains a clean dashboard contract under `dashboard`, including combined values such as:

```text
solar_total_power_w
solar_dc_mppt_power_w
solar_ac_pv_inverter_power_w
home_load_w
grid_power_w
grid_import_power_w
grid_export_power_w
battery_power_w
battery_charge_power_w
battery_discharge_power_w
inverter_charger_power_w
```

The goal of `status.json` is to expose values that are directly useful for a dashboard without flooding the consumer with every raw MQTT path.

## Raw diagnostics

For deep inspection, run the monitor manually with raw output:

```bash
~/.config/victron/conky.py --host 192.168.30.5 --raw-output
```

That writes:

```text
~/.cache/victron/raw.json
```

Or choose a custom raw path:

```bash
~/.config/victron/conky.py --host 192.168.30.5 --raw-output ~/.cache/victron/debug/raw.json
```

Raw output can include serial numbers, LAN details, device metadata, settings, and other sensitive values. Do not publish it without reviewing it.

## Offline snapshot test

If you captured a raw MQTT snapshot, you can build outputs without connecting to the GX device:

```bash
~/.config/victron/conky.py \
  --load-snapshot ~/.cache/victron/raw_mqtt_snapshot.json \
  --output ~/.cache/victron/status.json \
  --text-output ~/.cache/victron/conky.txt
```

With raw output:

```bash
~/.config/victron/conky.py \
  --load-snapshot ~/.cache/victron/raw_mqtt_snapshot.json \
  --output ~/.cache/victron/status.json \
  --text-output ~/.cache/victron/conky.txt \
  --raw-output ~/.cache/victron/raw.json
```

## Uninstall

Remove the service and installed runtime files, but keep cache/output/auth files:

```bash
./install.sh uninstall
```

This keeps:

```text
~/.cache/victron
```

## Purge

Remove the service, installed runtime, config, cache, saved auth, state, and generated outputs:

```bash
./install.sh purge
```

This removes:

```text
~/.config/victron
~/.cache/victron
```

## Troubleshooting

Check dependencies:

```bash
./install.sh check
```

If `systemctl --user` fails over SSH, the user systemd bus may not be available. Either run the command inside the desktop user's session or enable lingering:

```bash
sudo loginctl enable-linger "$USER"
```

If the service starts but no fresh output appears, check logs:

```bash
./install.sh logs
```

If authentication expired, refresh it in the foreground:

```bash
~/.config/victron/conky.py --host 192.168.30.5 --reset-auth
```
