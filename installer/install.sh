#!/bin/bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
export LC_ALL=C

payload_hash=@PAYLOAD_SHA256@
payload_bytes=@PAYLOAD_BYTES@
image_bytes=@IMAGE_BYTES@
image_release=@IMAGE_RELEASE@
arm_translation=@ARM_TRANSLATION@
update_only=@UPDATE_ONLY@
installer=$(readlink -f -- "${BASH_SOURCE[0]}")
app_dir=/usr/local/lib/android-traffic-inspector
uninstaller=/usr/local/bin/android-traffic-inspector-uninstall
app_files=(mitmweb android_inspector.py build-manifest.json)

fail() {
    printf 'Android Traffic Inspector: %s\n' "$*" >&2
    exit 1
}

if [[ "$update_only" == 1 ]]; then
    app_files=(android_inspector.py)
    if [[ "$#" == 0 ]]; then
        set -- --update
    fi
fi

if [[ "${1:-}" == --help && "$#" == 1 ]]; then
    if [[ "$update_only" == 1 ]]; then
        printf 'Usage: bash %s [--update | --check | --help]\n' "$installer"
        printf 'Run without options to update Inspector on an existing installation.\n'
        printf 'This bundle reuses your installed mitmweb and Waydroid.\n'
        exit
    fi
    printf 'Usage: bash %s [--no-system-ca | --system-ca] [--no-software-rendering]\n' "$installer"
    printf '       bash %s [--update | --check | --manifest | --help]\n' "$installer"
    printf 'Run without options to install and add the local capture CA to Android system trust.\n'
    printf 'Use --no-system-ca to skip adding or updating the CA. --system-ca explicitly enables the default.\n'
    printf 'Setup configures ANGLE/Pastel software rendering. Use --no-software-rendering to leave graphics settings as they are.\n'
    printf 'Use --update to replace Inspector while keeping Waydroid and your capture data.\n'
    printf 'Use --check to verify the bundle and target distro, or --manifest to list bundled components.\n'
    if [[ "$arm_translation" == 1 ]]; then printf 'This installer includes Android 13 ARM translation.\n'; fi
    exit 0
fi

detect_platform() {
    [[ "$(dpkg --print-architecture)" == amd64 ]] || fail "This installer requires x86-64."
    . /etc/os-release
    case "${ID:-}:${VERSION_ID:-}" in
        debian:13) platform=debian-13 ;;
        ubuntu:24.04) platform=ubuntu-24.04 ;;
        *) fail "Supported desktops are Debian 13 and Ubuntu 24.04." ;;
    esac
}

verify_payload() {
    payload_line=$(awk '/^__ANDROID_INSPECTOR_PAYLOAD__$/ { print NR + 1; exit }' "$installer")
    [[ "$payload_line" ]] || fail "The installer is missing its payload."
    printf 'Verifying installer payload…\n' >&2
    if ! tail -n "+$payload_line" -- "$installer" |
        sha256sum --check --status <(printf '%s  -\n' "$payload_hash"); then
        fail "The installer is incomplete or corrupt. Copy it again from the build PC."
    fi
}

is_initialized() {
    [[ -s /var/lib/waydroid/waydroid.cfg && -d /var/lib/waydroid/rootfs ]] &&
    /usr/bin/python3 - /var/lib/waydroid/waydroid.cfg <<'PY'
import configparser
from pathlib import Path
import sys

config = configparser.ConfigParser()
config.read(sys.argv[1])
images = Path(config.get("waydroid", "images_path", fallback="/var/lib/waydroid/images"))
sys.exit(not all((images / name).exists() for name in ("system.img", "vendor.img")))
PY
}

# Add requirements when several destinations share the same filesystem.
check_disk_space() {
    local path bytes device available
    local -A required free label
    while (( $# )); do
        path=$1 bytes=$2
        shift 2
        device=$(stat -Lc '%d' "$path")
        available=$(df -B1 --output=avail "$path" | tail -n 1)
        required[$device]=$(( ${required[$device]:-0} + bytes ))
        free[$device]=$available
        label[$device]=$path
    done
    for device in "${!required[@]}"; do
        (( free[$device] >= required[$device] )) ||
            fail "Free at least ${required[$device]} bytes on the filesystem containing ${label[$device]}."
    done
}

require_existing_install() {
    [[ -f "$app_dir/android_inspector.py" && -x "$app_dir/mitmweb" ]] ||
        fail "No existing Inspector installation found. Run the installer without --update first."
}

install_app_files() {
    local source=$1 file
    install -d -m 0755 "$app_dir" /usr/local/bin
    for file in "${app_files[@]}"; do
        install -m 0755 "$source/$file" "$app_dir/.$file.new"
    done
    install -m 0755 "$source/uninstall.py" "${uninstaller}.new"
    for file in "${app_files[@]}"; do
        mv -fT -- "$app_dir/.$file.new" "$app_dir/$file"
    done
    mv -fT -- "${uninstaller}.new" "$uninstaller"
}

verify_payload
if [[ "${1:-}" == --manifest && "$#" == 1 ]]; then
    [[ "$update_only" == 0 ]] || fail "This app update contains only the Inspector scripts."
    tail -n "+$payload_line" -- "$installer" | tar -xOf - build-manifest.json
    exit
fi

detect_platform
if [[ "${1:-}" == --check && "$#" == 1 ]]; then
    printf 'Verified the offline installer for %s.\n' "$platform"
    exit
fi

if [[ "${1:-}" == --update && "$#" == 1 ]]; then
    [[ "$EUID" != 0 ]] || fail "Run the updater as your desktop user. It will request administrator approval."
    command -v sudo >/dev/null || fail "This desktop needs sudo for its administrator approval prompt."
    require_existing_install
    inspector_data="${XDG_DATA_HOME:-$HOME/.local/share}/local.android.Inspector"
    (umask 077; mkdir -p -- "$inspector_data"; touch -- "$inspector_data/session.lock")
    (
        exec 8<"$inspector_data/session.lock"
        flock -n 8 || fail "Close Android Traffic Inspector before updating."
        printf 'Updating Inspector from this bundle. Waydroid and your capture data will be kept.\n'
        sudo -- /bin/bash "$installer" --system-update
    )
    /usr/bin/python3 "$app_dir/android_inspector.py" --install
    printf 'Android Traffic Inspector update complete.\n'
    exit
fi

if [[ "${1:-}" == --system-update && "$#" == 1 ]]; then
    [[ "$EUID" == 0 ]] || fail "System update requires administrator approval."
    require_existing_install
    exec 9>/run/lock/android-traffic-inspector-install.lock
    flock -n 9 || fail "An Inspector install, update, or uninstall is already running."
    stage=$(mktemp -d /var/tmp/android-traffic-inspector-update.XXXXXXXX)
    trap 'rm -rf -- "$stage"' EXIT
    tail -n "+$payload_line" -- "$installer" |
        tar -xf - --no-same-owner -C "$stage" "${app_files[@]}" uninstall.py
    install_app_files "$stage"
    exit
fi

[[ "$update_only" == 0 ]] || fail "This bundle only updates Inspector. Use --help."

image_dir=/etc/waydroid-extra/images
image_parent=${image_dir%/*}

system_install=
system_ca=1
software_rendering=1
if [[ "${1:-}" == --system-install ]]; then
    [[ "$EUID" == 0 ]] || fail "System setup requires administrator approval."
    system_install=1
    # The privileged process receives the CA on stdin only when requested.
    system_ca=
    shift
fi
for option in "$@"; do
    case "$option" in
        --system-ca) system_ca=1 ;;
        --no-system-ca) system_ca= ;;
        --no-software-rendering) software_rendering= ;;
        *) fail "Unknown argument: $option. Use --help." ;;
    esac
done

if [[ ! "$system_install" ]]; then
    [[ "$EUID" != 0 ]] || fail "Run this installer as your desktop user. It will request administrator approval."
    [[ "${XDG_SESSION_TYPE:-}" == wayland ]] || fail "Sign in to a Wayland desktop session and retry."
    command -v sudo >/dev/null || fail "This desktop needs sudo for its administrator approval prompt."
    printf 'Setup will use the bundled packages and Android images for %s.\n' "$platform"
    if [[ "$arm_translation" == 1 ]]; then
        printf 'Setup will enable ARM translation in the bundled Android image.\n'
    fi
    args=(--system-install)
    if [[ "$software_rendering" ]]; then
        printf 'Setup will configure ANGLE/Pastel software rendering in Android.\n'
    else
        args+=(--no-software-rendering)
    fi
    if [[ "$system_ca" ]]; then
        printf 'This adds your local capture CA to Android system trust. Stop Waydroid before continuing.\n'
        bootstrap=$(mktemp -d)
        trap 'rm -rf -- "$bootstrap"' EXIT
        tail -n "+$payload_line" -- "$installer" |
            tar -xf - -C "$bootstrap" mitmweb android_inspector.py
        ca=$(/usr/bin/python3 "$bootstrap/android_inspector.py" --prepare-ca --mitmweb "$bootstrap/mitmweb")
        sudo -- /bin/bash "$installer" "${args[@]}" --system-ca < "$ca"
    else
        sudo -- /bin/bash "$installer" "${args[@]}"
    fi
    /usr/bin/python3 "$app_dir/android_inspector.py" --install
    exit
fi

# Serialize setup even when two desktop users run the installer at the same time.
exec 9>/run/lock/android-traffic-inspector-install.lock
flock -n 9 || fail "An Android Traffic Inspector installation is already running."

needs_images=1
if is_initialized; then
    needs_images=0
elif [[ -e "$image_dir" || -L "$image_dir" ]]; then
    if [[ -L "$image_dir" || ! -s "$image_dir/system.img" || ! -s "$image_dir/vendor.img" ||
          ! -f "$image_dir/.android-inspector-release" ]] ||
       [[ "$(cat "$image_dir/.android-inspector-release")" != "$image_release" ]]; then
        fail "Existing Android images at $image_dir belong to another setup. Initialize that Waydroid installation first."
    fi
    needs_images=0
fi
check_disk_space /var/tmp "$payload_bytes" /usr 1073741824 /etc "$(( needs_images * image_bytes ))"

if [[ "$system_ca" || "$software_rendering" || "$arm_translation" == 1 ]]; then
    if [[ "$system_ca" ]]; then
        [[ "${SUDO_UID:-}" =~ ^[1-9][0-9]*$ ]] || fail "Run certificate setup from your desktop account."
    fi
    if command -v waydroid >/dev/null && waydroid status | grep -Eq '^Session:[[:space:]]+RUNNING'; then
        fail "Stop Waydroid before updating its Android configuration."
    fi
    if is_initialized; then
        [[ -f "$image_dir/.android-inspector-release" ]] ||
            fail "This option requires Android images installed by Android Traffic Inspector."
        if [[ ( "$arm_translation" == 1 || "$software_rendering" ) ]] &&
           [[ "$(cat "$image_dir/.android-inspector-release")" != "$image_release" ]]; then
            fail "ARM translation and software rendering require the pinned Android image included in this installer."
        fi
        /usr/bin/python3 - "$image_dir" "$system_ca" "$arm_translation" <<'PY' || fail "These options require the bundled images. CA setup and ARM translation also require overlays."
import configparser
import sys

config = configparser.ConfigParser()
config.read("/var/lib/waydroid/waydroid.cfg")
assert config.get("waydroid", "images_path") == sys.argv[1]
if sys.argv[2] or sys.argv[3] == "1":
    assert config.getboolean("waydroid", "mount_overlays", fallback=True)
PY
    fi
fi

umask 022
stage=$(mktemp -d /var/tmp/android-traffic-inspector.XXXXXXXX)
image_stage=
cleanup() {
    rm -rf -- "$stage"
    if [[ -n "$image_stage" ]]; then
        rm -rf -- "$image_stage"
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ "$system_ca" ]]; then
    head -c 65536 > "$stage/capture-ca.input"
fi

tail -n "+$payload_line" -- "$installer" | tar -xf - --no-same-owner -C "$stage"
repository="$stage/packages/$platform"
mkdir -p "$stage/apt/lists/partial" "$stage/apt/cache/partial"
printf 'deb [trusted=yes] file:%s ./\n' "$repository" > "$stage/apt/sources.list"
cat > "$stage/apt/apt.conf" <<EOF
Dir::Etc::parts "/dev/null";
Dir::Etc::main "/dev/null";
Dir::Etc::sourcelist "$stage/apt/sources.list";
Dir::Etc::sourceparts "/dev/null";
Dir::Etc::preferences "/dev/null";
Dir::Etc::preferencesparts "/dev/null";
Dir::State::lists "$stage/apt/lists";
Dir::Cache::archives "$stage/apt/cache";
Dir::Cache::pkgcache "";
Dir::Cache::srcpkgcache "";
APT::Sandbox::User "root";
Acquire::Languages "none";
APT::Update::Error-Mode "any";
EOF
export APT_CONFIG="$stage/apt/apt.conf"
mapfile -t roots < "$repository/roots"
missing=()
for package in "${roots[@]}"; do
    status=$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)
    if [[ "$status" != 'install ok installed' ]]; then
        missing+=("$package")
    fi
done

if (( ${#missing[@]} )); then
    apt-get update
    printf '\nProposed offline package transaction\n'
    apt-get --simulate --no-remove --no-install-recommends install "${missing[@]}" ||
        fail "The bundled packages cannot satisfy this PC's installed dependencies. Review the APT error above."
    apt-get --yes --no-remove --no-install-recommends install "${missing[@]}"
fi
unset APT_CONFIG

if ! is_initialized; then
    if (( needs_images )); then
        install -d -m 0755 "$image_parent"
        image_stage=$(mktemp -d "$image_parent/.android-inspector.XXXXXXXX")
        printf 'Extracting the bundled Android system and vendor images…\n'
        /usr/bin/python3 - "$stage" "$image_stage" <<'PY'
from pathlib import Path
import shutil
import sys
from zipfile import ZipFile

source, target = map(Path, sys.argv[1:])
for name in ("system", "vendor"):
    with ZipFile(source / f"{name}.zip") as image:
        with image.open(f"{name}.img") as reader, (target / f"{name}.img").open("wb") as writer:
            shutil.copyfileobj(reader, writer, length=4 * 1024 * 1024)
PY
        printf '%s\n' "$image_release" > "$image_stage/.android-inspector-release"
        chmod 0755 "$image_stage"
        mv -T -- "$image_stage" "$image_dir"
        image_stage=
    fi
    # This preinstalled-image path makes Waydroid's initializer skip OTA lookups.
    waydroid init
    is_initialized || fail "Waydroid initialization failed. See the output above and waydroid log."
fi

if [[ "$system_ca" ]]; then
    overlay=/var/lib/waydroid/overlay
    trust_dir="$overlay/system/etc/security/cacerts"
    receipt="$overlay/.android-inspector-ca-owner"
    openssl x509 -in "$stage/capture-ca.input" -out "$stage/capture-ca.pem" &&
        openssl x509 -in "$stage/capture-ca.pem" -noout -checkend 0 >/dev/null ||
        fail "The supplied capture certificate could not be read or is expired."
    openssl x509 -in "$stage/capture-ca.pem" -noout -ext basicConstraints | grep -q 'CA:TRUE' ||
        fail "The supplied certificate is not a CA."
    hash=$(openssl x509 -in "$stage/capture-ca.pem" -noout -subject_hash_old)
    [[ "$hash" =~ ^[0-9a-f]{8}$ ]] || fail "Could not calculate the Android certificate name."
    destination="$trust_dir/$hash.0"
    if [[ -f "$receipt" ]]; then
        read -r owner name < "$receipt" || fail "Could not read the existing Android CA receipt."
        [[ "$owner" == "$SUDO_UID" && "$name" == "$hash.0" ]] ||
            fail "The Android system CA already belongs to another installer or user."
    elif [[ -e "$destination" || -L "$destination" ]]; then
        fail "Android already has a system overlay certificate with this name."
    fi
    install -d -m 0755 "$trust_dir"
    install -m 0644 "$stage/capture-ca.pem" "$destination.new"
    printf '%s %s\n' "$SUDO_UID" "$hash.0" > "$receipt"
    mv -fT -- "$destination.new" "$destination"
    printf 'Android system CA installed.\n'
fi

if [[ "$software_rendering" ]]; then
    /usr/bin/python3 - <<'PY'
import configparser
import os
from pathlib import Path
import shutil
import stat
from tempfile import NamedTemporaryFile

path = Path("/var/lib/waydroid/waydroid.cfg")
config = configparser.ConfigParser(interpolation=None)
with path.open() as source:
    config.read_file(source)
if not config.has_section("properties"):
    config.add_section("properties")
properties = config["properties"]
software = {
    "ro.hardware.gralloc": "default",
    "ro.hardware.egl": "angle",
    "ro.hardware.vulkan": "pastel",
}
if any(properties.get(key) != value for key, value in software.items()):
    backup = path.with_suffix(".cfg.before-inspector-rendering")
    if not backup.exists():
        shutil.copy2(path, backup)
    properties.update(software)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        pending = Path(output.name)
        try:
            config.write(output)
            output.flush()
            pending.chmod(stat.S_IMODE(path.stat().st_mode))
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)
PY
fi
if [[ "$arm_translation" == 1 ]]; then
    /usr/bin/python3 "$stage/arm_translation.py"
fi
if [[ "$software_rendering" || "$arm_translation" == 1 ]]; then
    waydroid upgrade --offline
fi
if [[ "$software_rendering" ]]; then
    printf 'ANGLE/Pastel software rendering configured.\n'
fi
if [[ "$arm_translation" == 1 ]]; then
    printf 'ARM and ARM64 translation configured.\n'
fi

systemctl enable --now waydroid-container.service
install_app_files "$stage"
exit
__ANDROID_INSPECTOR_PAYLOAD__
