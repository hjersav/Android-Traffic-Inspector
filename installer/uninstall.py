#!/usr/bin/python3 -I
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///

"""Remove Android Traffic Inspector and, by default, Waydroid."""

import argparse
from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys


APP_ID = "local.android.Inspector"
SYSTEM_APP = Path("/usr/local/lib/android-traffic-inspector")
COMMAND = Path("/usr/local/bin/android-traffic-inspector-uninstall")
WAYDROID_STATE = Path("/var/lib/waydroid")
WAYDROID_RUNTIME = Path("/usr/lib/waydroid")
WAYDROID_DIRS = (WAYDROID_STATE, Path("/etc/waydroid-extra"), Path("/usr/share/waydroid-extra"))
WAYDROID_APT = tuple(map(Path, (
    "/etc/apt/sources.list.d/waydroid.list",
    "/etc/apt/sources.list.d/waydroid.sources",
    "/etc/apt/keyrings/waydroid.gpg",
    "/usr/share/keyrings/waydroid.gpg",
)))
SERVICE = "waydroid-container.service"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def reject_mounts(path):
    # Include bind mounts, even ones on the same filesystem.
    for line in Path("/proc/self/mountinfo").read_bytes().splitlines():
        encoded = line.split()[4]
        mount = Path(os.fsdecode(re.sub(rb"\\([0-7]{3})",
                                        lambda match: bytes([int(match[1], 8)]), encoded)))
        if mount.is_relative_to(path):
            raise ValueError(f"{mount} is still mounted. Unmount it before retrying.")


def remove_tree(path):
    reject_mounts(path.parent.resolve() / path.name)
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def remove_android_ca(uid):
    overlay = WAYDROID_STATE / "overlay"
    receipt = overlay / ".android-inspector-ca-owner"
    if not receipt.exists():
        return
    owner, name = receipt.read_text().split()
    if not re.fullmatch(r"[1-9][0-9]*", owner) or not re.fullmatch(r"[0-9a-f]{8}\.0", name):
        raise ValueError(f"Invalid CA receipt at {receipt}. Check it before retrying.")
    if int(owner) != uid:
        print("Leaving the Android capture CA managed by another desktop account.")
        return
    cert = overlay / "system/etc/security/cacerts" / name
    if cert.parent.resolve() != cert.parent:
        raise ValueError(f"Unexpected symlink in {cert.parent}. Check it before retrying.")
    cert.unlink(missing_ok=True)
    receipt.unlink()


def remove_waydroid_user_data(data_home, uid, stack):
    # Android can create directories the desktop user cannot traverse. Anchor
    # privileged deletion to a real, caller-owned XDG directory and data tree.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    stack.callback(os.close, fd)
    for part in data_home.parts[1:]:
        fd = os.open(part, flags, dir_fd=fd)
        stack.callback(os.close, fd)
    entry = os.stat("waydroid", dir_fd=fd, follow_symlinks=False)
    if os.fstat(fd).st_uid != uid or entry.st_uid != uid or not stat.S_ISDIR(entry.st_mode):
        raise ValueError(f"Expected a user-owned Waydroid data directory at {data_home / 'waydroid'}.")
    path = Path(os.readlink(f"/proc/self/fd/{fd}")) / "waydroid"
    reject_mounts(path)
    return fd


def system_remove(keep_waydroid, user_data):
    uid = int(os.environ.get("SUDO_UID", "0"))
    if os.geteuid() != 0 or uid <= 0:
        raise ValueError("Run the uninstaller from your desktop account.")
    with ExitStack() as stack:
        lock = stack.enter_context(open("/run/lock/android-traffic-inspector-install.lock", "a"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        service = run("systemctl", "show", "--property=LoadState", "--value", SERVICE,
                      capture_output=True, text=True).stdout.strip()
        if keep_waydroid:
            # Preserve the renderer along with the rest of the guest setup.
            active = subprocess.run(["systemctl", "is-active", "--quiet", SERVICE]).returncode == 0
            if active:
                run("systemctl", "stop", SERVICE)
            try:
                remove_android_ca(uid)
            finally:
                if active:
                    run("systemctl", "start", SERVICE)
        else:
            if service != "not-found":
                run("systemctl", "stop", SERVICE)
            for path in (*WAYDROID_DIRS, WAYDROID_RUNTIME):
                reject_mounts(path)
            fd = remove_waydroid_user_data(user_data, uid, stack) if user_data else None
            package = subprocess.run(
                ["dpkg-query", "-W", "-f=${db:Status-Status}", "waydroid"],
                capture_output=True, text=True,
            )
            if package.returncode == 0 and package.stdout != "not-installed":
                run("dpkg", "--no-act", "--purge", "waydroid")
                run("dpkg", "--purge", "waydroid")
            if WAYDROID_RUNTIME.exists() or WAYDROID_RUNTIME.is_symlink():
                owners = subprocess.run(
                    ["dpkg-query", "-S", str(WAYDROID_RUNTIME), f"{WAYDROID_RUNTIME}/*"],
                    capture_output=True, text=True,
                    env=dict(os.environ, LC_ALL="C"),
                )
                if owners.stdout:
                    print(f"Keeping {WAYDROID_RUNTIME} because dpkg still lists package files there.")
                elif owners.returncode == 1 and owners.stderr.splitlines() == [
                    f"dpkg-query: no path found matching pattern {pattern}"
                    for pattern in (str(WAYDROID_RUNTIME), f"{WAYDROID_RUNTIME}/*")
                ]:
                    remove_tree(WAYDROID_RUNTIME)
                else:
                    raise ValueError(f"Could not check package ownership for {WAYDROID_RUNTIME}: "
                                     f"{owners.stderr.strip()}")
            if fd is not None:
                shutil.rmtree("waydroid", dir_fd=fd)
            for path in WAYDROID_DIRS:
                remove_tree(path)
            for path in WAYDROID_APT:
                path.unlink(missing_ok=True)
        remove_tree(SYSTEM_APP)
        COMMAND.unlink(missing_ok=True)


def main():
    os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    if sys.argv[1:2] == ["--system-remove"] and len(sys.argv) == 4:
        mode, data = sys.argv[2:]
        if mode not in {"keep", "purge"} or (data and not Path(data).is_absolute()):
            raise ValueError("Invalid internal uninstall options.")
        system_remove(mode == "keep", Path(data) if data else None)
        return

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep-waydroid", action="store_true",
                        help="keep Waydroid, Android data, images, rendering settings and ARM translation")
    parser.add_argument("--keep-inspector-data", action="store_true",
                        help="keep your Inspector data, including the capture CA private key")
    parser.add_argument("--dry-run", action="store_true", help="show the removal plan and exit")
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise ValueError("Run as your desktop user. The uninstaller requests sudo after confirmation.")

    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share").resolve()
    inspector = data_home / APP_ID
    android = data_home / "waydroid"
    applications = data_home / "applications"
    print(f"Remove the system Inspector files at {SYSTEM_APP}, its menu entry, and its installed uninstaller.")
    if args.keep_inspector_data:
        print(f"Keep {inspector}, including its private key. Keep any backup of that key private.")
    else:
        print(f"Permanently delete {inspector}, including the CA private key and local Inspector settings.")
        print("A future installation will generate a new CA. Android clients must trust that new CA.")
    if args.keep_waydroid:
        print("Keep Waydroid, its graphics settings, and ARM translation.")
        print("Remove the Android system CA managed by this account.")
        print("Apps that relied on that CA will no longer trust it through Android system trust.")
    else:
        print("Purge the Waydroid package and remove its standard system paths:")
        for path in (*WAYDROID_DIRS, WAYDROID_RUNTIME, *WAYDROID_APT):
            print(f"  {path}")
        print(f"Permanently delete {android} and this account's Waydroid app shortcuts.")
        print("This erases installed Android apps, app data, accounts, Android files, images,")
        print("overlays, rendering settings and backups, and ARM translation.")
        print("Purging the shared package affects every Linux user.")
    print("Exported captures, installer downloads, other users' home data, custom locations,")
    print("manually imported certificates, and shared Linux dependencies are left in place.")
    print("Back up anything you want to keep. Close Inspector and stop Waydroid before uninstalling.")
    if args.dry_run:
        return

    with ExitStack() as stack:
        if (inspector / "session.lock").exists():
            lock = stack.enter_context((inspector / "session.lock").open("rb"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.keep_waydroid and (inspector / "android-proxy.json").exists():
            raise ValueError("A proxy cleanup is pending. Open Inspector and close it normally before retrying.")
        if shutil.which("waydroid"):
            status = subprocess.run(["waydroid", "status"], capture_output=True, text=True)
            if re.search(r"^Session:\s+RUNNING", status.stdout, re.MULTILINE):
                raise ValueError("Stop the Waydroid session before retrying.")
        if not sys.stdin.isatty() or input("Type UNINSTALL to continue: ") != "UNINSTALL":
            print("Uninstall canceled.")
            return
        mode = "keep" if args.keep_waydroid else "purge"
        data = str(data_home) if mode == "purge" and android.is_dir() and not android.is_symlink() else ""
        run("sudo", "--", "/usr/bin/python3", "-I", Path(__file__).resolve(), "--system-remove", mode, data)
        if not args.keep_waydroid:
            if android.is_symlink():
                android.unlink()
            for shortcut in applications.glob("waydroid.*.desktop"):
                shortcut.unlink()
        (applications / f"{APP_ID}.desktop").unlink(missing_ok=True)
        if not args.keep_inspector_data:
            remove_tree(inspector)
        print("Android Traffic Inspector uninstalled.")


if __name__ == "__main__":
    try:
        main()
    except BlockingIOError:
        sys.exit("Close Android Traffic Inspector and finish any installer or uninstaller before retrying.")
    except (EOFError, KeyboardInterrupt):
        sys.exit("Uninstall interrupted. Rerun with --dry-run to review the removal scope.")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"Uninstall stopped: {error}. You can retry after fixing the problem.")
