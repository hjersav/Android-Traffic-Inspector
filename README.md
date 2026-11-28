# Android Traffic Inspector

Launch Waydroid and mitmweb together to inspect HTTP and HTTPS requests and
responses from your Android testing environment. The build prepares an installer
that works offline on x86-64 Debian 13 and Ubuntu 24.04 Wayland desktops.

## Build the offline installer

On an online Debian build machine, install uv, curl, GnuPG,
`debian-archive-keyring`, and `apt-utils`. Run:

```sh
uv run installer/build.py all --clean
```

The builder downloads official Waydroid Android images and the standalone
mitmweb release, checks their pinned SHA-256 hashes, and resolves the host
packages using signed APT repositories and an isolated APT state. The bundle
contains these upstream downloads, the launcher, and package metadata. It can
be built on a machine with no Waydroid installation.
The build script uses Python 3.11 or later, which uv can provide.

The output is `dist/Android-Traffic-Inspector-linux-amd64.run`. Run it with
`--manifest` to inspect the included versions, source URLs, and hashes.
Allow several gigabytes for build and installation staging.
`--clean` removes the download and package cache after a successful build.

### ARM app support

The default build includes libndk for ARM and ARM64 apps on the bundled
x86-64 Android 13 image. To build without the translator, run:

```sh
uv run installer/build.py all --without-arm-translation --clean
```

When included, setup applies libndk to the Android system overlay and saves
the previous Waydroid configuration. It installs no
Android apps. After starting Android, verify the guest reports `arm64-v8a` with
`sudo waydroid shell getprop ro.product.cpu.abilist`. App compatibility can vary.
The ARM add-on includes separately licensed binaries and is intended for private
builds.

## Install on an offline PC

The target needs a compatible kernel, a Wayland desktop, and sudo.
The offline installer uses the target's system Python and works without uv.
Stop any running Waydroid session before setup. Copy the generated installer
to the target and run:

```sh
bash Android-Traffic-Inspector-linux-amd64.run --check
bash Android-Traffic-Inspector-linux-amd64.run
```

Approve the system setup when prompted. After installation, open **Android
Traffic Inspector** from the applications menu and approve Android's ADB
authorization prompt if it appears. Stop a separately running Waydroid session
before launching the inspector. The traffic viewer opens in your default
browser. Closing the tab leaves capture running, and you can reopen it using
the local URL printed in the launcher terminal. Closing the Android window,
shutting down Android, or pressing Ctrl+C in the launcher terminal stops
capture. If Android disconnects before proxy cleanup, the launcher restores
the previous settings when you open it again.

### Export a capture

Inspector opens a companion **Readable capture export** browser tab. Click
**Download readable HAR** to save all flows currently retained by mitmweb as a
`.har` JSON file. This includes readable request and response headers and bodies
when the app's traffic is visible to the proxy. Open the file in a HAR viewer or
a text editor.

In the browser viewer, choose **File → Save** before stopping capture. This
downloads all currently retained flows as a mitmproxy capture. To export only
the flows that match the search filter, choose **File → Save filtered**. Use
**File → Open** to open a saved capture in mitmweb.

Both HAR and mitmproxy capture files can contain cookies, authorization headers,
and request or response bodies. Review them before sharing.

Setup configures ANGLE with the Pastel software Vulkan driver for the bundled
Android 13 image. This avoids the GPU buffer import crash seen on some
Wayland desktops. Software rendering uses more CPU and may be slower.
Pass `--no-software-rendering` to leave the existing graphics settings alone.
When setup changes the renderer, it saves the previous config as
`/var/lib/waydroid/waydroid.cfg.before-inspector-rendering`.

## Update an existing installation

From a source checkout, build a small update bundle using your existing Python
3.11 or later and uv. It builds offline even after `--clean`. Save any live
capture you want to keep and close Inspector before running the update.

```sh
uv run --offline --no-python-downloads installer/build.py update
bash dist/Android-Traffic-Inspector-update-linux-amd64.run
```

Approve sudo when prompted. The small bundle replaces the Inspector launcher
and uninstall command, and refreshes the menu entry for your account. It
reuses the installed mitmweb, Waydroid, and system packages. Your Android apps
and data, capture CA, and graphics and ARM settings are preserved.

If you already have a newer full installer, you can also run it with
`--update` to replace the bundled mitmweb along with the Inspector scripts.
Use normal setup to apply the full installer's Waydroid configuration.

## Install Android apps

Use the **Android Apps** window to select an APK, an XAPK containing APKs,
or the base and split APKs for a single app. The window lists installed
third-party package IDs and refreshes after a successful installation. You
can also select **Refresh** after installing apps elsewhere. XAPK bundles
requiring separate OBB data are unsupported.

## HTTPS and connection monitoring

Setup adds the local capture CA to Android system trust by default. Both
this step and ARM translation use the bundled Waydroid images and require
overlays. The installer generates or reuses a CA on this PC and adds its
public certificate to Waydroid's Android system overlay. The private key stays
in your Inspector user data directory. Linux's system and browser trust
stores are unchanged.

Use `--no-system-ca` to skip adding or updating the certificate during setup.
For Android user-level trust, open `http://mitm.it` inside Android and follow
its certificate instructions.

HTTPS content is visible when the Android app uses the proxy and accepts its
certificate. To let a host connect through the proxy with its original TLS
connection, use `--pass-through HOST`. The flag can be repeated. To display
IP addresses, ports, and timestamps for direct Android traffic on the Waydroid
bridge, use `--connections`, which requests sudo for tcpdump. The viewer and
the proxy listen on loopback.

```sh
python3 /usr/local/lib/android-traffic-inspector/android_inspector.py \
  --pass-through example.com --connections
```

## Uninstall

Close Inspector and stop Waydroid before uninstalling. Review the removal
plan, then type `UNINSTALL` when prompted and approve sudo.

```sh
android-traffic-inspector-uninstall --dry-run
android-traffic-inspector-uninstall
```

For an older installation, run `uv run installer/uninstall.py` from this
source folder with the same options. For offline use with an existing system
Python, run `/usr/bin/python3 -I installer/uninstall.py`.

| Option | Effect |
| --- | --- |
| `--keep-waydroid` | Keeps Waydroid, Android apps and data, images, graphics settings, and ARM translation. Removes the Inspector-managed Android system CA for this account. |
| `--keep-inspector-data` | Keeps this account's Inspector data directory, including the capture CA private key. |
| `--dry-run` | Shows the removal plan without prompting or asking for sudo. |

The options can be combined. Full removal permanently deletes the Android
apps, accounts, app data, and files under the current user's Waydroid data
directory. It purges the shared Waydroid package and deletes standard Waydroid
images, overlays, settings, dedicated repository files, and leftover
runtime files under `/usr/lib/waydroid` when no installed package claims
that directory. Other desktop
users lose access to the shared Waydroid setup.

Deleting the Inspector data loses the existing capture CA private key. A
reinstall will generate a new CA that clients must trust. Keeping Waydroid
still removes the Android system certificate managed by this account. If
the uninstaller reports pending proxy cleanup, launch Inspector and close it
normally before retrying with `--keep-waydroid`.

Back up data you want to keep. The uninstaller leaves shared Linux packages,
other users' home directories, custom image locations, downloaded installers,
exported captures, and manually imported certificates in place.

## License and release contents

The launcher, build scripts, and documentation in this repository are
[MIT licensed](LICENSE). The offline installer bundles components covered by
their respective upstream licenses. Before distributing a generated binary
bundle, review the licenses and satisfy the notice and corresponding-source
requirements for the exact versions in its manifest. See [Waydroid licensing](https://waydro.id/licensing.html),
[Debian redistribution guidance](https://www.debian.org/CD/vendors/legal), and
[mitmproxy licensing](https://github.com/mitmproxy/mitmproxy/blob/main/LICENSE).
This repository is intended for source distribution and local builds.
