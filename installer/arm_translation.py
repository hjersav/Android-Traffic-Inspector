"""Install the optional Android 13 native bridge into a Waydroid system overlay."""

import configparser
from io import StringIO
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import sys
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

PROPERTIES = {
    "ro.product.cpu.abilist": "x86_64,x86,arm64-v8a,armeabi-v7a,armeabi",
    "ro.product.cpu.abilist32": "x86,armeabi-v7a,armeabi",
    "ro.product.cpu.abilist64": "x86_64,arm64-v8a",
    "ro.dalvik.vm.native.bridge": "libndk_translation.so",
    "ro.enable.native.bridge.exec": "1",
    "ro.vendor.enable.native.bridge.exec": "1",
    "ro.vendor.enable.native.bridge.exec64": "1",
    "ro.ndk_translation.version": "0.2.3",
    "ro.dalvik.vm.isa.arm": "x86",
    "ro.dalvik.vm.isa.arm64": "x86_64",
}
INIT = b"on post-fs-data\n    exec u:r:su:s0 root root -- /system/bin/sh /system/etc/resetprop.sh\n"
LOAD_PROPERTIES = b"""#!/system/bin/sh
while IFS='=' read -r name value; do
    [ -n "$name" ] && /system/etc/resetprop "$name" "$value"
done < /vendor/waydroid.prop
"""


def members(archive):
    for member in archive.infolist():
        segments = PurePosixPath(member.filename).parts
        if len(segments) < 3 or segments[1] != "prebuilts" or member.is_dir():
            continue
        relative = Path(*segments[2:])
        if ".." in relative.parts or relative.parts[0] not in ("bin", "etc", "lib", "lib64"):
            raise ValueError(f"Invalid ARM archive path {member.filename}")
        if stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG):
            raise ValueError(f"Unexpected file type in ARM archive: {member.filename}")
        yield relative, member


def write_file(path, content, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False)
    pending = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        pending.chmod(mode)
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def configure(stage, waydroid):
    config_file = waydroid / "waydroid.cfg"
    config = configparser.ConfigParser(interpolation=None)
    config.read(config_file)
    if config["waydroid"].get("arch") != "x86_64" or not config["waydroid"].getboolean("mount_overlays"):
        raise ValueError("ARM translation requires x86-64 Waydroid with overlays enabled.")
    current = config.get("properties", "ro.dalvik.vm.native.bridge", fallback="0")
    if current not in ("", "0", PROPERTIES["ro.dalvik.vm.native.bridge"]):
        raise ValueError("Another Android native bridge is already configured.")

    overlay = waydroid / "overlay/system"
    init_hook = overlay / "etc/init/resetprop.rc"
    disabled_hook = init_hook.with_suffix(".rc.disabled")
    loader = {
        overlay / "etc/resetprop": ((stage / "resetprop").read_bytes(), 0o755),
        overlay / "etc/resetprop.sh": (LOAD_PROPERTIES, 0o755),
        init_hook: (INIT, 0o644),
    }
    present = [path.is_file() for path in loader]
    # The graphics diagnostic temporarily renames the init hook.
    disabled_loader = dict(loader)
    disabled_loader[disabled_hook] = disabled_loader.pop(init_hook)
    restore_hook = not os.path.lexists(init_hook) and all(
        path.is_file() and not path.is_symlink() and path.read_bytes() == contents
        for path, (contents, _) in disabled_loader.items()
    )
    if any(present) and not all(present) and not restore_hook:
        raise ValueError("An incomplete property loader already exists in the Waydroid overlay.")

    with ZipFile(stage / "libndk.zip") as archive:
        entries = list(members(archive))
        if Path("lib64/libndk_translation.so") not in {name for name, _ in entries}:
            raise ValueError("The ARM64 translation library is missing from the archive.")
        for relative, member in entries:
            dest = overlay / relative
            if dest.is_symlink() or (dest.exists() and dest.read_bytes() != archive.read(member)):
                raise ValueError(f"The ARM package conflicts with {dest}.")
        backup = config_file.with_suffix(".cfg.before-libndk")
        if not backup.exists():
            shutil.copy2(config_file, backup)
        for relative, member in entries:
            dest = overlay / relative
            if not dest.exists():
                write_file(dest, archive.read(member), 0o755 if relative.parts[0] == "bin" else 0o644)
    if restore_hook:
        os.replace(disabled_hook, init_hook)
    elif not any(present):
        for dest, (content, mode) in loader.items():
            write_file(dest, content, mode)
    if not config.has_section("properties"):
        config.add_section("properties")
    config["properties"].update(PROPERTIES)
    config_text = StringIO()
    config.write(config_text)
    write_file(config_file, config_text.getvalue().encode(), stat.S_IMODE(config_file.stat().st_mode))


if __name__ == "__main__":
    try:
        configure(Path(__file__).resolve().parent, Path("/var/lib/waydroid"))
    except (OSError, ValueError, configparser.Error) as error:
        sys.exit(f"ARM translation: {error}")
