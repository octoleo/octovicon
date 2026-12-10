#!/usr/bin/env bash
# Register the shared OctoLeo APT source on Ubuntu.
set -euo pipefail

die() { printf 'OctoLeo APT: %s\n' "$*" >&2; exit 1; }
(( EUID == 0 )) || die "Run with sudo."
# shellcheck source=/dev/null
. /etc/os-release
case "${ID:-}/${VERSION_ID:-}/${VERSION_CODENAME:-}" in
    ubuntu/24.04/noble|ubuntu/26.04/resolute) ;;
    *) die "This APT feed supports Ubuntu 24.04 (noble) and 26.04 (resolute)." ;;
esac
origin=${VDM_PACKAGES_URL:-https://get.vastdevelopmentmethod.com}
origin=${origin%/}
[[ $origin =~ ^https://[a-zA-Z0-9.-]+(:[0-9]+)?$ ]] || die "Expected an HTTPS registry origin."
feed=$origin/api/packages/octoleo/debian
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
expected=$(<"$root/.github/vdm-apt-fingerprint")
[[ $expected =~ ^[0-9A-F]{40}$ ]] || die "Invalid trusted signing-key fingerprint."

temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
curl --disable --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --connect-timeout 15 --max-time 60 --retry 2 "$feed/repository.key" -o "$temp/registry.key"
gpg=(gpg --no-options --homedir "$temp" --batch)
"${gpg[@]}" --import "$temp/registry.key"
actual=$("${gpg[@]}" --with-colons --list-keys | awk -F: '$1=="pub"{p=1} $1=="fpr" && p{print $10; p=0}')
[[ $actual == "$expected" ]] || die "Registry signing key does not match $expected."
"${gpg[@]}" --export "$expected" > "$temp/keyring"
[[ -s $temp/keyring ]] || die "Could not export registry signing key."
keyring=/etc/apt/keyrings/vdm-octoleo.gpg
cat > "$temp/source" <<SOURCE
Types: deb
URIs: $feed
Suites: $VERSION_CODENAME
Components: main
Architectures: $(dpkg --print-architecture)
Signed-By: $keyring
SOURCE
install -D -m 0644 "$temp/keyring" "$keyring"
install -D -m 0644 "$temp/source" /etc/apt/sources.list.d/vdm-octoleo.sources
printf 'Configured the signed OctoLeo APT feed for %s. Run apt update to refresh its index.\n' "$VERSION_CODENAME"
