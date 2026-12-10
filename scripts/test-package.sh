#!/usr/bin/env bash
# Destructive integration test for a clean, disposable, booted Ubuntu VM.
# Exercises the release .deb, a real user manager, and both APT removal modes.
set -Eeuo pipefail
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
[[ ( $# == 1 || $# == 2 ) && $EUID == 0 ]] || die "Usage: sudo $0 path/to/octovicon.deb [published-version-to-upgrade-from]"
baseline=${2:-}
[[ $(cat /proc/1/comm) == systemd ]] || die "This test requires a booted systemd VM"
deb=$(realpath "$1")
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
[[ $(dpkg-deb -f "$deb" Package) == octovicon && $(dpkg-deb -f "$deb" Architecture) == all ]] || die 'Unexpected package'
version=$(dpkg-deb -f "$deb" Version)
[[ $version == "$(<VERSION)" ]] || die 'Unexpected release version'
[[ -z $(dpkg-query -W -f='${db:Status-Abbrev}' octovicon 2>/dev/null) ]] || die 'Test requires a clean VM'
user=octovicon-test
home=/home/$user
[[ ! -e $home ]] && ! id "$user" >/dev/null 2>&1 || die "Test account $user already exists"
work=$(mktemp -d)
export DEBIAN_FRONTEND=noninteractive
useradd -m -s /bin/bash "$user"
uid=$(id -u "$user")
as_user() {
    runuser -u "$user" -- env HOME="$home" XDG_RUNTIME_DIR="/run/user/$uid" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
        XDG_CONFIG_HOME="$home/.config" XDG_CACHE_HOME="$home/.cache" XDG_STATE_HOME="$home/.local/state" "$@"
}
ctl() { as_user systemctl --user "$@"; }
cleanup() {
    local rc=$?
    trap - EXIT
    set +e
    if (( rc )); then journalctl -b --no-pager "_UID=$uid" -n 100; fi
    apt-get -qy purge octovicon >/dev/null 2>&1
    loginctl disable-linger "$user"
    loginctl terminate-user "$user"
    systemctl stop "user@$uid.service"
    userdel -r "$user"
    rm -rf -- "$work"
    exit "$rc"
}
trap cleanup EXIT
trap 'echo "Package lifecycle test failed at line $LINENO" >&2' ERR

loginctl enable-linger "$user"
systemctl start "user@$uid.service"
for ((i=0; i<50; i++)); do ctl show-environment >/dev/null 2>&1 && break; sleep 0.2; done
ctl set-environment HOME="$home" XDG_RUNTIME_DIR="/run/user/$uid" XDG_CONFIG_HOME="$home/.config" \
    XDG_CACHE_HOME="$home/.cache" XDG_STATE_HOME="$home/.local/state" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus"

# Stage locally so the _apt user can read an artifact from any checkout.
chmod 0755 "$work"
install -m0644 -- "$deb" "$work/release.deb"
if [[ -n $baseline ]]; then
    dpkg --compare-versions "$baseline" lt "$version" || die 'Baseline must precede the candidate version'
    # The workflow enrolled this VM in the signed feed for its Ubuntu suite.
    apt-get -qy install "octovicon=$baseline"
    [[ $(as_user octovicon --version) == "OctoViCon $baseline" ]]
    profile=$home/upgrade-profile
    old_config=$profile/config/octovicon/config.json
    old_auth=$profile/cache/octovicon/auth.json
    upgrade_cli() {
        as_user env XDG_CONFIG_HOME="$profile/config" XDG_CACHE_HOME="$profile/cache" octovicon "$@"
    }
    upgrade_cli configure --host cerbo-upgrade.local --write-interval 6 --compact-json
    as_user mkdir -pm0700 "$profile/cache/octovicon"
    # Match the mode used by the 3.0.0 session writer, including on hosts with default ACLs.
    as_user install -m0600 /dev/null "$old_auth"
    as_user tee "$old_auth" >/dev/null <<'AUTH'
{"type":"venus_session","host":"cerbo-upgrade.local","session_cookie":"integration-fixture-only"}
AUTH
    # Test the normal cached session file without contacting an external device.
    check_private_files() {
        local path mode owner
        for path in "$old_config" "$old_auth"; do
            mode=$(stat --format=%a -- "$path")
            owner=$(stat --format=%u -- "$path")
            [[ $mode == 600 && $owner == "$uid" ]] ||
                die "Expected $path to have mode 600 and owner $uid, found mode $mode and owner $owner"
        done
    }
    check_private_files
    sha256sum "$old_config" "$old_auth" > "$work/before-upgrade.sha256"
    as_user octovicon enable
    ctl is-enabled --quiet octovicon.service
    apt-get -qy --only-upgrade install "$work/release.deb"
    [[ $(dpkg-query -W -f='${Version}' octovicon) == "$version" ]]
    [[ $(upgrade_cli --version) == "OctoViCon $version" ]]
    ctl is-enabled --quiet octovicon.service
    [[ $(ctl is-active octovicon.service || :) == inactive ]]
    install -o "$user" -m0600 tests/fixtures/cerbo-snapshot.json "$profile/input.json"
    upgrade_cli run --load-snapshot "$profile/input.json"
    [[ -s $profile/cache/octovicon/status.json && -s $profile/cache/octovicon/conky.txt ]]
    sha256sum --check "$work/before-upgrade.sha256"
    check_private_files
    as_user octovicon disable
    apt-get -qy purge octovicon
    sha256sum --check "$work/before-upgrade.sha256"
    printf 'APT upgrade from published %s to %s passed.\n' "$baseline" "$version"
fi

apt-get -qy install "$work/release.deb" bash-completion man-db
[[ $(dpkg-query -W -f='${Version}' octovicon) == "$version" ]]
[[ $(as_user sh -c 'command -v octovicon') == /usr/bin/octovicon ]]
[[ $(as_user octovicon --version) == "OctoViCon $version" ]]
as_user octovicon -h > "$work/help"
grep -Fq configure "$work/help"
as_user env MANPAGER=cat MANWIDTH=100 man octovicon > "$work/man"
grep -Fq configure "$work/man"
as_user bash --noprofile --norc -s <<'BASH'
cd "$HOME" || exit 1
source /usr/share/bash-completion/bash_completion || exit 1
spec=$(complete -p -D) || exit 1
[[ $spec =~ -F[[:space:]]+([^[:space:]]+) ]] || exit 1
"${BASH_REMATCH[1]}" octovicon || :
spec=$(complete -p octovicon) || exit 1
[[ $spec =~ -F[[:space:]]+([^[:space:]]+) ]] || exit 1
handler=${BASH_REMATCH[1]}
COMP_WORDS=(octovicon conf)
COMP_CWORD=1
COMP_LINE='octovicon conf'
COMP_POINT=${#COMP_LINE}
COMPREPLY=()
"$handler" octovicon conf octovicon
[[ " ${COMPREPLY[*]} " == *' configure '* ]]
BASH

unit=octovicon.service
[[ $(realpath "$(ctl show -p FragmentPath --value "$unit")") == "/usr/lib/systemd/user/$unit" ]]
[[ $(ctl is-enabled "$unit" || :) == disabled ]]
[[ $(ctl is-active "$unit" || :) == inactive ]]
[[ ! -e $home/.config/octovicon && ! -e $home/.cache/octovicon ]]
# Exercise the distributed ExecStart and missing-config behavior before adding
# the offline snapshot. A service must never wait for a password prompt here.
ctl start "$unit" || :
for ((i=0; i<50; i++)); do [[ $(ctl is-failed "$unit" || :) == failed ]] && break; sleep 0.2; done
[[ $(ctl show -p ExecMainStatus --value "$unit") == 2 ]]
[[ $(ctl show -p NRestarts --value "$unit") == 0 ]]
ctl reset-failed "$unit"

as_user octovicon configure --host cerbo.local
# Run a snapshot through the installed monitor under systemd, holding the
# successful unit active so that removal can exercise the stop operation.
install -o "$user" -m0600 tests/fixtures/cerbo-snapshot.json "$home/cerbo.json"
dropdir=$home/.config/systemd/user/$unit.d
as_user mkdir -p "$dropdir"
as_user tee "$dropdir/offline-test.conf" >/dev/null <<'UNIT'
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=
ExecStart=/usr/bin/octovicon run --load-snapshot %h/cerbo.json
UNIT
ctl daemon-reload
as_user octovicon enable --now
ctl is-enabled --quiet "$unit"
ctl is-active --quiet "$unit"
[[ -s $home/.cache/octovicon/status.json && -s $home/.cache/octovicon/conky.txt ]]
as_user python3 -m json.tool "$home/.cache/octovicon/status.json" >/dev/null
as_user octovicon disable --now
[[ $(ctl is-enabled "$unit" || :) == disabled ]]
[[ $(ctl is-active "$unit" || :) == inactive ]]
as_user octovicon start
ctl is-active --quiet "$unit"
# The drop-in has served its purpose. Keep the currently active service for
# prerm, but don't leave a user unit definition around after the package goes.
as_user rm -f -- "$dropdir/offline-test.conf"
# A root invocation can leave a Python bytecode cache in the private directory.
# Exercise cleanup even when the builder disables implicit bytecode generation.
/usr/bin/python3 -m py_compile /usr/lib/octovicon/octovicon_tls.py
apt-get -qy remove octovicon
[[ ! -e /usr/bin/octovicon && ! -e /usr/lib/octovicon ]]
[[ ! -e /usr/lib/systemd/user/$unit && ! -e /usr/lib/systemd/user-preset/50-octovicon.preset ]]
[[ ! -e /usr/share/man/man1/octovicon.1.gz && ! -e /usr/share/bash-completion/completions/octovicon ]]
if ctl is-active --quiet "$unit"; then die 'Removal left the user service active'; fi
apt-get -qy purge octovicon
[[ -d $home/.config/octovicon && -s $home/.cache/octovicon/status.json ]]
printf 'Package lifecycle passed for OctoViCon %s.\n' "$version"
