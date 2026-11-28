#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///

"""Resolve and build the self-contained Android Traffic Inspector installer."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import shlex
import shutil
import subprocess
import tarfile
import zipfile

PROJECT = Path(__file__).resolve().parent.parent
BUILD = PROJECT / ".offline-build"
DOWNLOADS = BUILD / "downloads"
MITM_VERSION = "12.3.1"
MITM_URL = f"https://downloads.mitmproxy.org/{MITM_VERSION}/mitmproxy-{MITM_VERSION}-linux-x86_64.tar.gz"
RELEASE_DATE = "20260927"
SYSTEM_NAME = f"lineage-20.0-{RELEASE_DATE}-VANILLA-waydroid_x86_64-system.zip"
VENDOR_NAME = f"lineage-20.0-{RELEASE_DATE}-MAINLINE-waydroid_x86_64-vendor.zip"
IMAGE_BASE = "https://downloads.sourceforge.net/project/waydroid/images"
ASSETS = (
    ("system.zip", f"{IMAGE_BASE}/system/lineage/waydroid_x86_64/{SYSTEM_NAME}",
     "053552725bf4ae25e2d3f7e6f1947203294aa9d73dc17fe1f3abe646e5d3bd8a", RELEASE_DATE),
    ("vendor.zip", f"{IMAGE_BASE}/vendor/waydroid_x86_64/{VENDOR_NAME}",
     "d911b8353f6c807b94790b1c41c67e863a9f3dcd1cf3ec0232351398235afd7a", RELEASE_DATE),
    ("mitmproxy.tar.gz", MITM_URL,
     "f7b4237f5702f6cd21357fe6e4680a7e905f8f9b816b872230d018ea696c34d5", MITM_VERSION),
)
ARM_ASSETS = (
    ("libndk.zip",
     "https://github.com/supremegamers/vendor_google_proprietary_ndk_translation-prebuilt/archive/68734c52556d3d7a6db34c603dd9276915c29f2f.zip",
     "a142d1586c9eafb5edf62277110f2128bc03066179a6783bcaa33ee322e1cbd0", "0.2.3"),
    ("resetprop",
     "https://raw.githubusercontent.com/casualsnek/waydroid_script/4a50dabd97fcb632a608b1421105258862a5b994/bin/x86_64/resetprop",
     "a9db92fcef72e6b6ecc43fa3df51463de0c92e880f4f237dec91ce4254d9f27b",
     "4a50dabd97fcb632a608b1421105258862a5b994"),
)
ROOTS = (
    "waydroid", "adb", "cage", "python3", "python3-argon2", "python3-gi", "gir1.2-gtk-3.0",
    "xdg-utils", "dnsmasq-base", "uidmap", "ca-certificates", "openssl", "tcpdump",
)
PLATFORMS = ("debian-13", "ubuntu-24.04")
OUTPUT = PROJECT / "dist" / "Android-Traffic-Inspector-linux-amd64.run"
UPDATE_OUTPUT = PROJECT / "dist" / "Android-Traffic-Inspector-update-linux-amd64.run"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def download(url, destination, expected=None):
    if destination.is_file() and (expected is None or digest(destination) == expected):
        return
    temporary = destination.with_suffix(destination.suffix + ".part")
    run("curl", "--fail", "--location", "--retry", "2", "--proto", "=https",
        "--output", temporary, url)
    if expected and digest(temporary) != expected:
        raise ValueError(f"Checksum mismatch for {url}")
    temporary.replace(destination)


def keyring(path, url, fingerprint):
    download(url, path)
    # Export only the expected signing key into the keyring APT will use.
    selected = path.with_name(path.stem + "-selected.gpg")
    home = path.parent / "gnupg"
    home.mkdir(mode=0o700, exist_ok=True)
    run("gpg", "--batch", "--no-options", "--homedir", home, "--import", path)
    exported = run("gpg", "--batch", "--no-options", "--homedir", home, "--export",
                   fingerprint, capture_output=True).stdout
    if not exported:
        raise ValueError(f"Signing key {fingerprint} missing from {url}")
    selected.write_bytes(exported)
    return selected


def sources(platform, work):
    if platform == "debian-13":
        key = Path("/usr/share/keyrings/debian-archive-keyring.gpg")
        if not key.is_file():
            raise ValueError("Install debian-archive-keyring on the build PC.")
        options = f"[arch=amd64 signed-by={key}]"
        return [
            f"deb {options} https://deb.debian.org/debian {suite} main"
            for suite in ("trixie", "trixie-updates", "trixie-backports")
        ] + [f"deb {options} https://deb.debian.org/debian-security trixie-security main"]

    ubuntu = keyring(
        work / "ubuntu.gpg", "https://archive.ubuntu.com/ubuntu/project/ubuntu-archive-keyring.gpg",
        "F6ECB3762474EDA9D21B7022871920D1991BC93C",
    )
    waydroid = keyring(
        work / "waydroid.gpg", "https://repo.waydro.id/waydroid.gpg",
        "7CE0331F71E0A238BB1002D70E406D181DCEE19C",
    )
    return [
        f"deb [arch=amd64 signed-by={ubuntu}] https://archive.ubuntu.com/ubuntu {suite} main universe"
        for suite in ("noble", "noble-updates", "noble-security")
    ] + [f"deb [arch=amd64 signed-by={waydroid}] https://repo.waydro.id/ noble main"]


def package_set(platform, cached_indexes):
    print(f"Resolving {platform} from signed APT repositories…", flush=True)
    work = BUILD / platform
    archives = work / "archives"
    for folder in (archives, archives / "partial", work / "lists" / "partial"):
        folder.mkdir(parents=True, exist_ok=True)
    (work / "sources.list").write_text("\n".join(sources(platform, work)) + "\n")
    # Resolve the complete dependency closure without using this PC's installed packages.
    (work / "status").write_text("")
    config = work / "apt.conf"
    config.write_text(f"""
Dir::Etc::parts "/dev/null";
Dir::Etc::main "/dev/null";
Dir::Etc::sourcelist "{work}/sources.list";
Dir::Etc::sourceparts "/dev/null";
Dir::State::status "{work}/status";
Dir::State::lists "{work}/lists";
Dir::State::extended_states "{work}/extended_states";
Dir::Cache::archives "{archives}";
Dir::Cache::pkgcache "";
Dir::Cache::srcpkgcache "";
APT::Architecture "amd64";
APT::Architectures {{ "amd64"; }};
APT::Sandbox::User "{pwd.getpwuid(os.getuid()).pw_name}";
Acquire::Languages "none";
Acquire::PDiffs "false";
APT::Update::Error-Mode "any";
""")
    environment = dict(os.environ, APT_CONFIG=str(config), LC_ALL="C")
    if not cached_indexes:
        run("apt-get", "update", env=environment)
    request = ("--yes", "--no-install-recommends", "install", *ROOTS)
    # APT omits cached files from --print-uris. Use a separate cache for the inventory.
    listed = run("apt-get", "-o", f"Dir::Cache::archives={work}/uri-cache",
                 "-o", "Acquire::ForceHash=sha256", "--print-uris", *request, env=environment,
                 capture_output=True, text=True).stdout
    origins = {}
    for line in listed.splitlines():
        if line.startswith("'"):
            uri, name, _, checksum = shlex.split(line)
            algorithm, sha256 = checksum.split(":")
            if algorithm != "SHA256" or not uri.startswith("https://"):
                raise ValueError(f"Unexpected package URL or checksum for {name}")
            origins[name] = (uri, sha256)
    if not origins:
        raise ValueError(f"APT resolved no packages for {platform}.")
    cache_mode = ("--no-download",) if cached_indexes else ()
    run("apt-get", "--download-only", *cache_mode, *request, env=environment)

    repository = BUILD / "payload" / "packages" / platform
    repository.mkdir(parents=True, exist_ok=True)
    for old in repository.glob("*.deb"):
        old.unlink()
    packages = []
    for name, (uri, sha256) in sorted(origins.items()):
        archive = archives / name
        if not archive.is_file() or digest(archive) != sha256:
            raise ValueError(f"Missing APT download or checksum mismatch for {archive}")
        target = repository / name
        os.link(archive, target)
        name, version, arch = (
            run("dpkg-deb", "-f", target, field, capture_output=True, text=True).stdout.strip()
            for field in ("Package", "Version", "Architecture")
        )
        packages.append({"package": name, "version": version, "architecture": arch,
                         "url": uri, "sha256": sha256, "file": target.name})
    with (repository / "Packages").open("wb") as index:
        run("apt-ftparchive", "packages", ".", cwd=repository, stdout=index)
    (repository / "roots").write_text("\n".join(ROOTS) + "\n")
    (repository / "manifest.json").write_text(json.dumps(packages, indent=2) + "\n")


def make_payload(arm_translation):
    payload = BUILD / "payload"
    payload.mkdir(parents=True, exist_ok=True)
    downloads = []
    installed_image_bytes = 0
    for name, url, sha256, version in ASSETS:
        asset = DOWNLOADS / name
        if not asset.is_file() or digest(asset) != sha256:
            raise ValueError(f"Missing or invalid {asset}. Run the fetch step first.")
        downloads.append({"file": name, "url": url, "sha256": sha256, "version": version})
        if name.endswith(".zip"):
            with zipfile.ZipFile(asset) as archive:
                installed_image_bytes += archive.getinfo(name.removesuffix(".zip") + ".img").file_size
            destination = payload / name
            if destination.exists():
                destination.unlink()
            os.link(asset, destination)
        else:
            with tarfile.open(asset, "r:gz") as archive:
                item = next(member for member in archive if member.name.removeprefix("./") == "mitmweb")
                if not item.isfile():
                    raise ValueError("The mitmweb archive does not contain a regular binary.")
                with archive.extractfile(item) as binary, (payload / "mitmweb").open("wb") as output:
                    shutil.copyfileobj(binary, output)
            (payload / "mitmweb").chmod(0o755)

    manifest = {"downloads": downloads, "packages": {}}
    for platform in PLATFORMS:
        path = payload / "packages" / platform / "manifest.json"
        manifest["packages"][platform] = json.loads(path.read_text())
    names = ["android_inspector.py", "build-manifest.json", "mitmweb",
             "packages", "system.zip", "vendor.zip"]
    if arm_translation:
        manifest["arm_translation"] = []
        for name, url, sha256, version in ARM_ASSETS:
            asset = DOWNLOADS / name
            if not asset.is_file() or digest(asset) != sha256:
                raise ValueError(f"Missing or invalid {asset}. Run fetch --with-arm-translation first.")
            manifest["arm_translation"].append(
                {"file": name, "url": url, "sha256": sha256, "version": version}
            )
        names += [name for name, _, _, _ in ARM_ASSETS]
        names.append("arm_translation.py")
    (payload / "build-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    shutil.copyfile(PROJECT / "android_inspector.py", payload / "android_inspector.py")
    locations = {name: payload / name for name in names}
    locations["uninstall.py"] = Path(__file__).with_name("uninstall.py")
    if arm_translation:
        locations.update({name: DOWNLOADS / name for name, _, _, _ in ARM_ASSETS})
        locations["arm_translation.py"] = Path(__file__).with_name("arm_translation.py")
    return locations, installed_image_bytes


def normalize_tar_entry(entry):
    entry.uid = entry.gid = 0
    entry.uname = entry.gname = ""
    entry.mtime = 0
    entry.mode = 0o755 if entry.isdir() or entry.mode & 0o111 else 0o644
    return entry


def write_bundle(output, payload, image_bytes=0, arm_translation=False, update_only=False):
    output.parent.mkdir(parents=True, exist_ok=True)
    template = (Path(__file__).with_name("install.sh")).read_text()

    def header(payload_hash, payload_bytes):
        values = {"@PAYLOAD_SHA256@": payload_hash, "@PAYLOAD_BYTES@": f"{payload_bytes:<20}",
                  "@IMAGE_BYTES@": str(image_bytes), "@IMAGE_RELEASE@": RELEASE_DATE,
                  "@ARM_TRANSLATION@": str(int(arm_translation)),
                  "@UPDATE_ONLY@": str(int(update_only))}
        rendered = template
        for placeholder, value in values.items():
            rendered = rendered.replace(placeholder, value)
        return rendered.encode()

    temporary = output.with_suffix(output.suffix + ".part")
    try:
        with temporary.open("w+b") as bundle:
            provisional = header("0" * 64, 0)
            bundle.write(provisional)
            with tarfile.open(fileobj=bundle, mode="w|", format=tarfile.PAX_FORMAT,
                              dereference=True) as archive:
                for name, path in sorted(payload.items()):
                    archive.add(path, arcname=name, filter=normalize_tar_entry)
            payload_bytes = bundle.tell() - len(provisional)
            bundle.seek(len(provisional))
            payload_hash = hashlib.file_digest(bundle, "sha256").hexdigest()
            bundle.seek(0)
            bundle.write(header(payload_hash, payload_bytes))
        temporary.chmod(0o755)
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"Built {output} ({output.stat().st_size:,} bytes)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("all", "fetch", "packages", "assemble", "update"),
                        help="use update to package the Inspector scripts offline")
    parser.add_argument("--platform", choices=PLATFORMS)
    parser.add_argument("--cached-indexes", action="store_true",
                        help="rebuild package sets from the existing signed indexes and package cache")
    parser.add_argument("--output", type=Path)
    arm = parser.add_mutually_exclusive_group()
    arm.add_argument("--with-arm-translation", dest="arm_translation", action="store_true",
                     help="include the Android 13 libndk add-on (default)")
    arm.add_argument("--without-arm-translation", dest="arm_translation", action="store_false",
                     help="omit the Android 13 libndk add-on")
    parser.set_defaults(arm_translation=None)
    parser.add_argument("--clean", action="store_true",
                        help="remove the build cache after assembling the installer")
    args = parser.parse_args()
    if args.step == "update":
        if args.clean or args.platform or args.cached_indexes or args.arm_translation is not None:
            parser.error("update only accepts --output")
        write_bundle((args.output or UPDATE_OUTPUT).resolve(), {
            "android_inspector.py": PROJECT / "android_inspector.py",
            "uninstall.py": Path(__file__).with_name("uninstall.py"),
        }, update_only=True)
        return
    output = (args.output or OUTPUT).resolve()
    arm_translation = args.arm_translation is not False
    if args.clean and (args.step not in ("all", "assemble") or output.is_relative_to(BUILD)):
        parser.error("--clean needs an assembly step and an output outside .offline-build")
    if args.step in ("all", "fetch"):
        DOWNLOADS.mkdir(parents=True, exist_ok=True)
        for name, url, sha256, _ in ASSETS + (ARM_ASSETS if arm_translation else ()):
            download(url, DOWNLOADS / name, sha256)
    if args.step in ("all", "packages"):
        for platform in (args.platform,) if args.platform else PLATFORMS:
            package_set(platform, args.cached_indexes)
    if args.step in ("all", "assemble"):
        payload, image_bytes = make_payload(arm_translation)
        write_bundle(output, payload, image_bytes, arm_translation)
        if args.clean:
            shutil.rmtree(BUILD)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Build failed: {error}") from None
