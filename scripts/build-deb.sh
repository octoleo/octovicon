#!/usr/bin/env bash
# Build the same architecture-independent package for Noble and Resolute.
set -euo pipefail
umask 022
export LC_ALL=C
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

version=$(<VERSION)
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo 'Invalid VERSION (expected MAJOR.MINOR.PATCH)' >&2; exit 1; }
export SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH:-$(git log -1 --format=%ct 2>/dev/null || echo 0)}
[[ $SOURCE_DATE_EPOCH =~ ^[0-9]+$ ]] || { echo 'Invalid SOURCE_DATE_EPOCH' >&2; exit 1; }

mkdir -p dist
work=$(mktemp -d dist/.octovicon-XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
root=$work/package

install -Dm755 src/octovicon.py "$root/usr/lib/octovicon/octovicon.py"
install -m644 src/octovicon_tls.py VERSION "$root/usr/lib/octovicon/"
install -d "$root/usr/bin"
ln -s ../lib/octovicon/octovicon.py "$root/usr/bin/octovicon"
install -Dm644 systemd/octovicon.service "$root/usr/lib/systemd/user/octovicon.service"
install -Dm644 systemd/50-octovicon.preset "$root/usr/lib/systemd/user-preset/50-octovicon.preset"
install -Dm644 completions/octovicon "$root/usr/share/bash-completion/completions/octovicon"
install -Dm644 LICENSE "$root/usr/share/doc/octovicon/copyright"
install -d "$root/usr/share/man/man1"
gzip -n -9 -c docs/octovicon.1 > "$root/usr/share/man/man1/octovicon.1.gz"
gzip -n -9 -c README.md > "$root/usr/share/doc/octovicon/README.md.gz"

install -dm755 "$root/DEBIAN"
{
    printf 'Version: %s\n' "$version"
    printf 'Installed-Size: %s\n' "$(find "$root/usr" -printf '%y %s\n' | awk '{n += ($1 == "f" || $1 == "l" ? int(($2 + 1023) / 1024) : 1)} END {print n}')"
    cat packaging/debian/control
} > "$root/DEBIAN/control"
install -m755 packaging/debian/{postinst,prerm,postrm} "$root/DEBIAN"
(cd "$root" && find usr -type f -print0 | sort -z | xargs -0 md5sum) > "$root/DEBIAN/md5sums"
find "$root" -exec touch -h -d "@$SOURCE_DATE_EPOCH" {} +
target="dist/octovicon_${version}_all.deb"
dpkg-deb --root-owner-group -Zxz -z6 --threads-max=1 --build "$root" "$work/package.deb"
mv -- "$work/package.deb" "$target"
printf '%s\n' "$target"
