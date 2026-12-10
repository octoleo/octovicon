#!/usr/bin/env bash
# Publish one tested architecture-independent artifact to both Gitea suites.
set +x
set -euo pipefail
die() { printf 'APT publication: %s\n' "$*" >&2; exit 1; }

(( $# == 2 )) || die "Usage: $0 VERSION PACKAGE.deb"
version=$1 deb=$2
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "Expected a stable release version."
name=octovicon_${version}_all.deb
[[ $deb == */"$name" || $deb == "$name" ]] || die "Expected $name."
[[ -f $deb && ! -L $deb ]] || die "Missing release package."
[[ $(dpkg-deb -f "$deb" Package) == octovicon && $(dpkg-deb -f "$deb" Version) == "$version" &&
    $(dpkg-deb -f "$deb" Architecture) == all ]] || die "Unexpected package identity."
: "${VDM_PACKAGES_URL:=https://get.vastdevelopmentmethod.com}" "${VDM_PACKAGES_USER:?Missing publisher}" "${VDM_PACKAGES_TOKEN:?Missing token}"
origin=${VDM_PACKAGES_URL%/}
[[ $origin =~ ^https://[a-zA-Z0-9.-]+(:[0-9]+)?$ ]] || die "Expected an HTTPS registry origin."
pool=$origin/api/packages/octoleo/debian/pool

temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
curl_args=(--disable --silent --show-error --proto '=https' --connect-timeout 15 --max-time 120)
read_package() {
    curl "${curl_args[@]}" --location --proto-redir '=https' --retry 2 \
        --output "$temp/download.deb" --write-out '%{http_code}' "$1"
}
for suite in noble resolute; do
    public_url=$pool/$suite/main/$name
    code=$(read_package "$public_url")
    if [[ $code == 404 ]]; then
        # A failed connection or competing upload may have already committed the file.
        # Always reconcile using the anonymous APT URL before reporting success.
        code=$(
            printf 'Authorization: Basic %s\n' "$(printf '%s:%s' "$VDM_PACKAGES_USER" "$VDM_PACKAGES_TOKEN" | base64 -w0)" |
                curl "${curl_args[@]}" --header @- --upload-file "$deb" --output /dev/null \
                    --write-out '%{http_code}' "$pool/$suite/main/upload"
        ) || code=000
        case $code in
            201|409|000|5??) ;;
            *) die "Upload to $suite failed (HTTP $code)." ;;
        esac
        for delay in 0 1 2 4; do
            sleep "$delay"
            code=$(read_package "$public_url") || code=000
            [[ $code != 200 ]] || break
        done
    fi
    [[ $code == 200 ]] || die "Could not read $public_url (HTTP $code)."
    cmp -- "$deb" "$temp/download.deb" || die "$suite already serves different bytes for $version."
    printf 'Verified %s\n' "$public_url"
done
