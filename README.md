# OctoViCon

OctoViCon reads live telemetry from a Victron Cerbo GX or another compatible
Venus OS device and writes two local files. Conky can read the key-value pairs
in `conky.txt`. Other applications can read the same measurements and more
detail in `status.json`. The monitor authenticates over HTTPS and subscribes
to MQTT updates over a secure WebSocket. Conky is optional.

## Install on Ubuntu

Use the [OctoLeo APT feed](https://get.vastdevelopmentmethod.com/octoleo/-/packages)
for your Ubuntu release.

| Ubuntu | APT suite | Component |
| --- | --- | --- |
| 24.04 LTS | `noble` | `main` |
| 26.04 LTS | `resolute` | `main` |

If this machine already receives OctoVault or OctoSerat from that feed,
reuse its source. On a new machine, follow the
[OctoLeo repository setup guide](https://get.vastdevelopmentmethod.com/assets/install.html?owner=octoleo)
for your suite. Use its `Signed-By` keyring and verify the
[full signing-key fingerprint](.github/vdm-apt-fingerprint),
`D7AACCAC6EDB97EF1906EB46248D29AAC16BBD7F`. From a trusted checkout,
`sudo bash scripts/configure-vdm-apt.sh` sets up the source and checks the
fingerprint.

Even for a package marked `all`, use the native architecture shown by
`dpkg --print-architecture`. On amd64, check the OctoLeo entry in
`/etc/apt/sources.list.d/` to avoid requests for the `i386` index.
Keep the existing suite and keyring and use only one source.

- In the website’s `.sources` block, add `Architectures: amd64` above `Signed-By:` if missing.
- In `gitea.list`, put `arch=amd64` before `signed-by=` inside the brackets on the OctoLeo line.

```bash
sudo apt update
sudo apt install octovicon
octovicon --version
```

APT installs the command, Python MQTT dependency, systemd user unit,
`man octovicon`, and Bash completion. Each user configures and starts their
own monitor.

## First connection

Run the following in your normal user session. Use your Cerbo's hostname or
IP address in place of `cerbo.local`. The GX device must allow authenticated
MQTT over WebSocket.

```bash
octovicon configure --host cerbo.local
octovicon run
```

With default settings, a local GX with a self-signed certificate requires
first-use approval. OctoViCon shows its SHA-256 fingerprint before asking for the GX password. Compare it with a fingerprint
obtained from the device or its administrator through a trusted channel.
Type `yes` only if they match. The user service reuses the saved fingerprint
but cannot approve a new one.

Enter the GX password when prompted. OctoViCon saves a private session
and continues writing telemetry. The terminal reports where `status.json`
and `conky.txt` are written. With default paths, read the latest values in
another terminal.

```bash
head -n 20 "${XDG_CACHE_HOME:-$HOME/.cache}/octovicon/conky.txt"
```

Once readings appear, press Ctrl+C in the monitor terminal and let the user
service take over.

```bash
octovicon enable --now
octovicon status
```

| Task | Command |
| --- | --- |
| Start or stop monitoring for this session | `octovicon start` or `octovicon stop` |
| Apply saved settings to a running service | `octovicon restart` |
| Follow service logs | `octovicon logs --follow` |
| Stop now and turn off automatic startup | `octovicon disable --now` |
| See commands or options | `octovicon -h`, `octovicon configure -h`, `man octovicon` |

If the saved session expires, stop the service, run
`octovicon run --reset-auth` in a terminal, then press Ctrl+C and start the
service again. Run service commands as the account that owns the configuration.

## Connection troubleshooting

**The certificate changed.** OctoViCon stops before sending a password or
saved session to a server with a different pinned certificate. If your GX
certificate was replaced, verify the new SHA-256 fingerprint independently,
then run `octovicon run --trust-new-certificate` in a terminal to
approve it. If you cannot account for the change, leave the pin in place.
Renew an expired device certificate on the GX before accepting it.

**The GX uses a public address or private CA.** By default, OctoViCon checks
the certificate and hostname for public destinations. For a private CA, use
`--ca-file` with the path to its trusted PEM file when configuring the host.
Fingerprint approval is available only when the hostname resolves entirely
to private, loopback or link-local addresses.

**MQTT connected but no readings appeared.** Check the output paths reported
by `octovicon run`. The monitor writes dashboard readings into those files.
For a service, use `octovicon logs --follow` to see connection and write
messages. Verify that MQTT access is enabled on the GX if the files remain
empty or stale.

**You explicitly need an unverified connection.** For an unpinned device,
`octovicon run --insecure` skips certificate verification for that run.
`octovicon configure --insecure` saves the choice for future runs and the
user service. Existing profiles retain their saved choice. To restore
verification, run `octovicon configure --no-insecure` and restart the
service. Disabling verification may expose your password or saved session
to an impersonator. It cannot override a previously approved certificate pin.

## Use the readings

With default output paths, add this expression to your Conky text to display
the dashboard fields. Adjust the path if you set `XDG_CACHE_HOME` or choose a
custom `--text-output`.

```text
${execi 2 cat ~/.cache/octovicon/conky.txt}
```

For a single measurement, read `dashboard.power_flow.solar_total_power_w` in
`status.json`. For example, with `jq` installed, this prints solar power in
watts and battery charge in percent.

```bash
jq '{solar_w: .dashboard.power_flow.solar_total_power_w, battery_percent: .dashboard.battery.soc_percent}' \
  "${XDG_CACHE_HOME:-$HOME/.cache}/octovicon/status.json"
```

Consumers can use `timestamp_utc` and `connection.connected` to decide whether
a reading is current. The monitor replaces each output file atomically.

## Configure output or replay a snapshot

`octovicon configure` saves the settings you supply and keeps the remaining
settings. The same options on `octovicon run` apply only to that invocation.
To supply a host directly, use `octovicon run cerbo.local` or
`octovicon run --host cerbo.local`.
The following commands save a two-second write interval and change the JSON path.

```bash
octovicon configure --write-interval 2 --output "$HOME/.cache/octovicon/power.json"
octovicon restart
```

Use `--config FILE` with `configure` or `run` for another profile. The
packaged service uses the default configuration. If two devices are monitored
concurrently, give each its own cache directory and output paths.

Raw diagnostics are opt-in. With `run`, `--raw-output` and `--output-raw`
both accept an optional file path. Use `--include-raw` to write the default
`raw.json` in the cache directory. Raw data can contain serial numbers,
network details and device settings. Inspect it before sharing. To capture a snapshot in
the default cache directory and replay it without a device, first stop any
running service, then run the following commands. Press Ctrl+C after readings
appear in the first run.

```bash
octovicon run --raw-output
cache="${XDG_CACHE_HOME:-$HOME/.cache}/octovicon"
octovicon run --load-snapshot "$cache/raw.json" --cache-dir "$cache/replay" \
  --output "$cache/replay/status.json" --text-output "$cache/replay/conky.txt" --no-raw-output
```

## Files and removal

| Purpose | Default per-user location |
| --- | --- |
| Monitor settings | `~/.config/octovicon/config.json` |
| Approved local device certificates | `~/.config/octovicon/trusted-certificates/` (one fingerprint per host) |
| JSON and Conky outputs | `~/.cache/octovicon/status.json`, `~/.cache/octovicon/conky.txt` |
| Saved GX session and monitor state | `~/.cache/octovicon/auth.json`, `~/.cache/octovicon/state.json` |
| Optional raw diagnostics | `~/.cache/octovicon/raw.json` |

`XDG_CONFIG_HOME` and `XDG_CACHE_HOME` override the respective base directories.
Treat the saved session as a credential.

Each account that enabled the service can disable it before an administrator
removes the package.

```bash
octovicon disable --now
sudo apt remove octovicon
```

Use `sudo apt purge octovicon` to purge package-managed configuration.
Both APT operations leave per-user settings, credentials and output files in
place. To erase your own data, remove the OctoViCon configuration and cache
directories and any custom output files you chose. Keep the shared APT source
if you use other OctoLeo packages.

## Build and test from source

From the repository root, build the architecture-independent Debian package
with `dpkg-deb` and run the tests with Ubuntu's Python and Paho MQTT library.

```bash
sudo apt install dpkg-dev python3-paho-mqtt openssl
bash scripts/build-deb.sh
/usr/bin/python3 -m unittest discover -s tests -v
```

The sample below runs the packaged command against the repository's fixture
without a GX device or saved login. With default settings it prints
`solar_total_power_w=1170`.

```bash
preview=$(mktemp -d)
octovicon run --config "$preview/config.json" --cache-dir "$preview" \
  --load-snapshot tests/fixtures/cerbo-snapshot.json
grep '^solar_total_power_w=' "$preview/conky.txt"
```

Release CI tests the same package on both Ubuntu releases, then downloads
and installs it from the signed feed on each. The
[GitHub release](https://github.com/octoleo/octovicon/releases) includes the
package and its SHA-256 checksum.
