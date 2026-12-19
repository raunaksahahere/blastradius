#!/usr/bin/env bash
# Build a standalone installer for the current platform into dist/:
# .deb on Linux, .pkg on macOS, setup .exe on Windows (needs Inno Setup 6).
set -euo pipefail
cd "$(dirname "$0")/.."

version=$(sed -n 's/^version = "\(.*\)"/\1/p' Cargo.toml | head -n 1)
work=build/installer
rm -rf "$work"
mkdir -p "$work" dist

# A separate environment with the package itself built and installed, so that
# only what it needs ends up in the installer.
export UV_PROJECT_ENVIRONMENT=$work/venv
uv sync --quiet --locked --no-editable --no-default-groups --group package
uv run --no-sync pyinstaller --noconfirm --clean --log-level WARN \
  --name blastradius --console \
  --collect-all psycopg --collect-all psycopg_binary \
  --distpath "$work/app" --workpath "$work/pyinstaller" --specpath "$work" \
  packaging/entry.py
app=$work/app/blastradius
cp LICENSE "$app/LICENSE.txt"
uv run --no-sync pip-licenses --format=plain-vertical --with-license-file --no-license-path \
  --with-urls --ignore-packages blastradius >"$app/THIRD_PARTY_LICENSES.txt"

case "$(uname -s)" in
  Linux)
    arch=$(dpkg --print-architecture)
    root=$work/deb
    mkdir -p "$root/DEBIAN" "$root/usr/lib" "$root/usr/bin" "$root/usr/share/doc/blastradius"
    cp -r "$app" "$root/usr/lib/blastradius"
    ln -s ../lib/blastradius/blastradius "$root/usr/bin/blastradius"
    cp LICENSE "$root/usr/share/doc/blastradius/copyright"
    chmod -R u=rwX,go=rX "$root"
    glibc=$(ldd --version | sed -n '1s/.* //p')
    cat >"$root/DEBIAN/control" <<CONTROL
Package: blastradius
Version: $version
Architecture: $arch
Maintainer: raunaksahahere <raunaksahahere@users.noreply.github.com>
Homepage: https://github.com/raunaksahahere/blastradius
Section: database
Priority: optional
Depends: libc6 (>= $glibc)
Installed-Size: $(du -sk "$root/usr" | cut -f1)
Description: Predict the outage a PostgreSQL migration will cause
 Measures the locks a migration takes, simulates the lock queue and connection
 pools under your workload, and suggests safer ways to run it.
CONTROL
    output=dist/blastradius_${version}_${arch}.deb
    dpkg-deb --root-owner-group --build "$root" "$output" >/dev/null
    ;;
  Darwin)
    root=$work/pkg
    mkdir -p "$root/usr/local/lib" "$root/usr/local/bin"
    cp -R "$app" "$root/usr/local/lib/blastradius"
    ln -s ../lib/blastradius/blastradius "$root/usr/local/bin/blastradius"
    output=dist/blastradius-${version}-macos-$(uname -m).pkg
    pkgbuild --quiet --root "$root" --install-location / --version "$version" \
      --identifier io.github.raunaksahahere.blastradius "$output"
    ;;
  MINGW* | MSYS*)
    output=dist/blastradius-${version}-windows-x64-setup.exe
    # Without this, Git Bash rewrites the /D options as paths.
    MSYS2_ARG_CONV_EXCL='*' "${ISCC:-/c/Program Files (x86)/Inno Setup 6/ISCC.exe}" /Q \
      "/DVersion=$version" 'packaging\windows.iss'
    ;;
  *)
    echo "unsupported platform: $(uname -s)" >&2
    exit 1
    ;;
esac
echo "$output"
