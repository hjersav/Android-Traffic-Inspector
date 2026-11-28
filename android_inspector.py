#!/usr/bin/env python3
"""Start Waydroid and a local HTTP(S) inspector as one desktop app."""

import argparse
import base64
import contextlib
import ctypes
import fcntl
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile


APP_ID = "local.android.Inspector"
BUNDLED_MITMWEB = Path("/usr/local/lib/android-traffic-inspector/mitmweb")
LOOPBACK = "127.0.0.1"


class InspectorError(Exception):
    pass


class AndroidWindowClosed(Exception):
    pass


def run(*args):
    return subprocess.run(
        args, text=True, capture_output=True, check=True, timeout=10
    ).stdout.strip()


def android(device, *args):
    return device("shell", shlex.join(args))


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def waydroid_status():
    return {
        name: value.strip()
        for line in run("waydroid", "status").splitlines()
        for name, sep, value in [line.partition(":")]
        if sep
    }


def waydroid_device(session, closed, cleanup, adb, display):
    deadline = time.monotonic() + 150
    serial = None
    ui = None
    while time.monotonic() < deadline:
        if closed.is_set():
            raise AndroidWindowClosed
        if session.poll() is not None:
            raise InspectorError(
                "The Android window closed during startup. Check the output above and waydroid log."
            )
        try:
            status = waydroid_status()
            owner = status.get("Session user", "")
            if owner and not owner.endswith(f"({os.getuid()})"):
                raise InspectorError("Waydroid is running under another desktop user.")
            address = ipaddress.IPv4Address(status.get("IP address", ""))
            if ui is None:
                ui = subprocess.Popen(
                    ["waydroid", "show-full-ui"], env=display, start_new_session=True,
                )
                cleanup.callback(stop_process, ui)
                print("Waiting for Android. Approve the ADB prompt if it appears.", flush=True)
            serial = f"{address}:5555"
            device = partial(adb, "-s", serial)
            if device("get-state") == "device":
                if android(device, "getprop", "sys.boot_completed") == "1":
                    return device, address
            else:
                adb("connect", serial)
        except (subprocess.SubprocessError, ValueError):
            if serial:
                with contextlib.suppress(subprocess.SubprocessError):
                    adb("connect", serial)
        time.sleep(1)
    raise InspectorError(
        "Waydroid did not finish booting or allow ADB. Check the Android window for "
        "an ADB authorization prompt and see waydroid status for details."
    )


def mitmweb_path(override):
    executable = shutil.which(override or str(BUNDLED_MITMWEB))
    if executable:
        return executable
    if override:
        raise InspectorError(f"Cannot execute mitmweb at {override}.")
    raise InspectorError("Bundled mitmweb is missing. Rerun the offline installer.")


def stop_with_launcher(parent_pid):
    # Linux also stops the capture process when the launcher is killed without cleanup.
    pr_set_pdeathsig = 1
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(pr_set_pdeathsig, signal.SIGTERM, 0, 0, 0):
        os._exit(1)
    if os.getppid() != parent_pid:
        os._exit(1)


def managed_process(*command, **options):
    return subprocess.Popen(
        [sys.executable, __file__, "--exec-child", str(os.getpid()), *command],
        start_new_session=True, **options,
    )


def cage_client(ready):
    path = Path(os.environ["XDG_RUNTIME_DIR"]) / os.environ["WAYLAND_DISPLAY"]
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(str(path))
        pending = ready.with_suffix(".tmp")
        pending.write_text(str(path))
        pending.replace(ready)
        connection.recv(1)


def android_display(cleanup):
    directory = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
    ready = directory / "display"
    closed = threading.Event()
    compositor = managed_process(
        "cage", "--", sys.executable, __file__, "--cage-client", str(ready),
        stderr=subprocess.PIPE, text=True, env=dict(os.environ, WAYLAND_DEBUG="client"),
    )
    cleanup.callback(stop_process, compositor)

    def watch_window():
        with compositor.stderr as messages:
            for line in messages:
                if re.search(r"\bxdg_toplevel[@#]\d+\.close\(\)", line):
                    closed.set()
                elif not re.match(r"^\s*\[\s*\d+\.\d+\]", line):
                    sys.stderr.write(line)
        closed.set()

    threading.Thread(target=watch_window, daemon=True).start()
    deadline = time.monotonic() + 15
    while not ready.is_file():
        if closed.is_set() or compositor.poll() is not None or time.monotonic() >= deadline:
            raise InspectorError("Could not start the Android window. Check Cage's output above.")
        time.sleep(0.1)
    display = dict(os.environ, WAYLAND_DISPLAY=ready.read_text())
    display.pop("WAYLAND_SOCKET", None)
    return display, closed


def open_viewer(port, token, export_url):
    url = f"http://{LOOPBACK}:{port}/"

    def report_failure():
        print(f"Open {url} in your browser and enter this session password: {token}",
              file=sys.stderr, flush=True)

    for target in (f"{url}?token={token}", export_url):
        try:
            opener = subprocess.Popen(
                ["xdg-open", target], start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            report_failure()
            continue

        def wait_for_browser(process=opener):
            if process.wait() != 0:
                report_failure()

        threading.Thread(target=wait_for_browser, daemon=True).start()
    print(f"Traffic viewer: {url}", flush=True)
    print(f"Readable HAR export: {export_url}", flush=True)


def start_har_export_page(web_port, token, data_dir):
    export_key = secrets.token_urlsafe(32)
    viewer_url = f"http://{LOOPBACK}:{web_port}/?token={token}"

    class ExportServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format, *_args):
            pass

        def do_GET(self):
            if self.path != "/":
                self.send_error(404)
                return
            page = f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Android Traffic Inspector · Export</title>
<style>
body{{margin:0;background:#15191f;color:#eef2f7;font:16px system-ui,sans-serif}}
main{{max-width:720px;margin:12vh auto;padding:32px}}
h1{{font-size:1.7rem;margin:0 0 12px}}p{{color:#bbc4d0;line-height:1.55}}
button,a{{font:inherit}}button{{background:#1976d2;color:white;border:0;border-radius:6px;padding:12px 18px;cursor:pointer}}
button:disabled{{opacity:.6;cursor:wait}}a{{color:#8cc8ff}}#status{{min-height:1.5em;margin-top:16px}}
</style></head><body><main>
<h1>Readable capture export</h1>
<p>Download all HTTP flows currently retained by mitmweb as a HAR file. Open the
<code>.har</code> file in a browser HAR viewer or a text editor. Capture files can
contain credentials, cookies, and message bodies.</p>
<p><a href="{viewer_url}" target="_blank" rel="noopener">Open the mitmweb traffic viewer</a></p>
<button id="export">Download readable HAR</button><p id="status" role="status"></p>
</main><script>
const key={json.dumps(export_key)};
const button=document.getElementById("export");
const status=document.getElementById("status");
button.addEventListener("click",async()=>{{
  button.disabled=true; status.textContent="Preparing HAR…";
  try{{
    const response=await fetch("/export",{{method:"POST",headers:{{"X-ATI-Export-Key":key}}}});
    if(!response.ok){{throw new Error(await response.text()||"Export failed.")}}
    const blob=await response.blob();
    const link=document.createElement("a");
    link.href=URL.createObjectURL(blob);
    link.download=response.headers.get("Content-Disposition")?.match(/filename="?([^";]+)"?/)?.[1]||"android-traffic.har";
    document.body.appendChild(link); link.click(); link.remove();
    setTimeout(()=>URL.revokeObjectURL(link.href),30000);
    status.textContent="HAR downloaded. It contains all flows currently retained in mitmweb.";
  }}catch(error){{status.textContent="Export failed: "+error.message}}
  finally{{button.disabled=false}}
}});
</script></body></html>'''.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(page)

        def do_POST(self):
            expected_origin = f"http://{LOOPBACK}:{self.server.server_port}"
            if (self.path != "/export"
                    or self.headers.get("Origin") != expected_origin
                    or not secrets.compare_digest(
                        self.headers.get("X-ATI-Export-Key", ""), export_key
                    )):
                self.send_error(403)
                return
            name = f"android-traffic-{time.strftime('%Y%m%d-%H%M%S')}.har"
            temp_dir = Path(tempfile.mkdtemp(prefix="har-export-", dir=data_dir))
            output = temp_dir / name
            try:
                xsrf = mitmweb_xsrf_token(web_port, token)
                payload = json.dumps({"arguments": ["@all", str(output)]}).encode()
                request = Request(
                    f"http://{LOOPBACK}:{web_port}/commands/save.har",
                    data=payload,
                    headers={"Authorization": f"Bearer {token}",
                             "Content-Type": "application/json",
                             "Cookie": f"_mitmproxy_xsrf={xsrf}",
                             "X-Xsrftoken": xsrf,
                             "Origin": f"http://{LOOPBACK}:{web_port}",
                             "Sec-Fetch-Site": "same-origin"},
                    method="POST",
                )
                try:
                    with urlopen(request, timeout=120) as response:
                        result = json.loads(response.read() or b"{}")
                except HTTPError as error:
                    detail = error.read().decode("utf-8", "replace")
                    raise InspectorError(f"mitmweb rejected the HAR export: {detail}") from error
                except URLError as error:
                    raise InspectorError(f"Could not reach mitmweb: {error.reason}") from error
                if result.get("error"):
                    raise InspectorError(result["error"])
                if not output.is_file():
                    raise InspectorError("mitmweb did not create the HAR file.")
                size = output.stat().st_size
                if not size:
                    raise InspectorError("mitmweb created an empty HAR file.")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with output.open("rb") as capture:
                    shutil.copyfileobj(capture, self.wfile)
            except (InspectorError, OSError, ValueError, TimeoutError) as error:
                detail = str(error).encode("utf-8", "replace")
                self.send_response(500)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(detail)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(detail)
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)

    server = ExportServer((LOOPBACK, 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://{LOOPBACK}:{server.server_port}/"


def stop_har_export_page(server):
    server.shutdown()
    server.server_close()


def mitmweb_xsrf_token(port, token):
    key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    request = (
        f"GET /updates?token={token} HTTP/1.1\r\n"
        f"Host: {LOOPBACK}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        f"Authorization: Bearer {token}\r\n"
        f"Origin: http://{LOOPBACK}:{port}\r\n"
        "Sec-Fetch-Site: same-origin\r\n\r\n"
    ).encode("ascii")
    with socket.create_connection((LOOPBACK, port), timeout=10) as connection:
        connection.sendall(request)
        response = bytearray()
        while b"\r\n\r\n" not in response:
            chunk = connection.recv(4096)
            if not chunk:
                break
            response.extend(chunk)
            if len(response) > 65536:
                raise InspectorError("mitmweb returned oversized response headers.")
    headers = bytes(response).split(b"\r\n\r\n", 1)[0].split(b"\r\n")
    if not headers or b" 101 " not in headers[0]:
        status = headers[0].decode("ascii", "replace") if headers else "no response"
        raise InspectorError(f"Could not establish an authenticated mitmweb session ({status}).")
    for header in headers[1:]:
        name, separator, value = header.partition(b":")
        if separator and name.lower() == b"set-cookie":
            cookie = value.strip().split(b";", 1)[0]
            cookie_name, separator, cookie_value = cookie.partition(b"=")
            if separator and cookie_name == b"_mitmproxy_xsrf":
                return cookie_value.decode("ascii")
    raise InspectorError("mitmweb did not provide its XSRF token.")


def app_command(target, *args, timeout=15):
    with managed_process(*target, *args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True) as process:
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            stop_process(process)
            raise InspectorError("Android did not finish the operation in time.") from None
        if process.returncode:
            if "INSTALL_FAILED_NO_MATCHING_ABIS" in output:
                raise InspectorError(
                    "This app’s CPU architecture is unsupported by the running Android guest."
                )
            raise InspectorError(output.strip() or "ADB could not complete the operation.")
        return output


def xapk_members(bundle):
    apks = [entry for entry in bundle.infolist()
            if not entry.is_dir() and entry.filename.lower().endswith(".apk")]
    if any(name.lower().endswith(".obb") for name in bundle.namelist()):
        raise InspectorError("XAPK bundles with separate OBB data are unsupported.")
    if len(apks) == 1:
        return apks
    try:
        manifest = json.loads(bundle.read("manifest.json"))
        names = [entry["file"] for entry in manifest["split_apks"]]
        if not names or len(names) != len(set(names)) or sorted(names) != sorted(
            entry.filename for entry in apks
        ):
            raise ValueError
        return [bundle.getinfo(name) for name in names]
    except (KeyError, TypeError, ValueError) as error:
        raise InspectorError("The XAPK does not contain a valid split APK set.") from error


def install_android_app(target, paths, scratch):
    if len(paths) == 1 and paths[0].suffix.lower() == ".xapk":
        try:
            with ZipFile(paths[0]) as bundle, tempfile.TemporaryDirectory(dir=scratch) as stage:
                entries = xapk_members(bundle)
                if sum(entry.file_size for entry in entries) > shutil.disk_usage(stage).free:
                    raise InspectorError("There is not enough temporary space to unpack the XAPK.")
                unpacked = []
                for index, entry in enumerate(entries):
                    apk = Path(stage) / f"split-{index}.apk"
                    with bundle.open(entry) as source, apk.open("wb") as output:
                        shutil.copyfileobj(source, output)
                    unpacked.append(apk)
                install_android_app(target, unpacked, scratch)
        except (BadZipFile, NotImplementedError, RuntimeError) as error:
            raise InspectorError(f"Could not unpack the XAPK: {error}") from error
        return
    if not paths or any(path.suffix.lower() != ".apk" for path in paths):
        raise InspectorError("Select one XAPK or one or more APKs belonging to the same app.")
    command = "install" if len(paths) == 1 else "install-multiple"
    app_command(target, command, "-r", *(str(path) for path in paths), timeout=300)


def installed_android_apps(target):
    output = app_command(target, "shell", "pm", "list", "packages", "-3")
    return sorted({line.removeprefix("package:").strip() for line in output.splitlines()
                   if line.startswith("package:")}, key=str.casefold)


def show_apps_window(port, address, scratch):
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk

    target = ("adb", "-H", LOOPBACK, "-P", str(port), "-s", f"{address}:5555")
    window = Gtk.Window(title="Android Apps")
    window.set_default_size(460, 360)
    window.connect("destroy", Gtk.main_quit)
    content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=16)
    window.add(content)
    toolbar = Gtk.Box(spacing=8)
    content.pack_start(toolbar, False, False, 0)
    install = Gtk.Button(label="Install APK or XAPK…")
    toolbar.pack_start(install, False, False, 0)
    refresh = Gtk.Button(label="Refresh")
    toolbar.pack_end(refresh, False, False, 0)
    heading = Gtk.Label(label="Installed apps", xalign=0)
    content.pack_start(heading, False, False, 0)
    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    content.pack_start(scroll, True, True, 0)
    packages = Gtk.ListStore(str)
    listing = Gtk.TreeView(model=packages, headers_visible=False)
    listing.append_column(Gtk.TreeViewColumn("Package", Gtk.CellRendererText(), text=0))
    scroll.add(listing)
    status = Gtk.Label(xalign=0, wrap=True, selectable=True)
    content.pack_start(status, False, False, 0)

    def finish(message, names):
        if names is not None:
            packages.clear()
            for name in names:
                packages.append((name,))
            heading.set_text(f"Installed apps ({len(names)})")
        status.set_text(message)
        install.set_sensitive(True)
        refresh.set_sensitive(True)
        return False

    def update(paths=()):
        install.set_sensitive(False)
        refresh.set_sensitive(False)
        status.set_text("Installing…" if paths else "Loading installed apps…")

        def work():
            message = ""
            names = None
            try:
                if paths:
                    install_android_app(target, paths, scratch)
                    name = paths[0].name if len(paths) == 1 else "split APKs"
                    message = f"Installed {name}."
                names = installed_android_apps(target)
            except (InspectorError, OSError) as error:
                message = f"{message}\n{error}".strip()
            GLib.idle_add(finish, message, names)

        threading.Thread(target=work, daemon=True).start()

    def choose_file(_button):
        chooser = Gtk.FileChooserDialog(title="Choose an Android app", transient_for=window,
                                        action=Gtk.FileChooserAction.OPEN)
        chooser.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Install", Gtk.ResponseType.OK)
        chooser.set_select_multiple(True)
        filter_apks = Gtk.FileFilter()
        filter_apks.set_name("Android packages (*.apk, *.xapk)")
        filter_apks.add_pattern("*.[aA][pP][kK]")
        filter_apks.add_pattern("*.[xX][aA][pP][kK]")
        chooser.add_filter(filter_apks)
        try:
            paths = tuple(map(Path, chooser.get_filenames())) if chooser.run() == Gtk.ResponseType.OK else ()
        finally:
            chooser.destroy()
        if paths:
            update(paths)

    install.connect("clicked", choose_file)
    refresh.connect("clicked", lambda _button: update())
    window.connect("delete-event", lambda *_args: not install.get_sensitive())
    window.show_all()
    update()
    Gtk.main()


def free_ports():
    with contextlib.ExitStack() as stack:
        listeners = [stack.enter_context(socket.socket()) for _ in range(3)]
        for listener in listeners:
            listener.bind((LOOPBACK, 0))
        return tuple(listener.getsockname()[1] for listener in listeners)


def wait_for_ports(process, name, *ports):
    deadline = time.monotonic() + 30
    for port in ports:
        while True:
            if process.poll() is not None:
                raise InspectorError(f"{name} exited during startup. See its output above.")
            try:
                with socket.create_connection((LOOPBACK, port), timeout=0.5):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise InspectorError(f"{name} did not open its local listeners.")
                time.sleep(0.2)


def prepare_ca(data_dir, override):
    ca_dir = data_dir / "mitmweb"
    certificate = ca_dir / "mitmproxy-ca-cert.pem"
    if not certificate.is_file():
        _, proxy_port, web_port = free_ports()
        process = managed_process(
            mitmweb_path(override), "--listen-host", LOOPBACK, "--listen-port", str(proxy_port),
            "--web-host", LOOPBACK, "--web-port", str(web_port),
            "--set", "web_open_browser=false", "--set", f"confdir={ca_dir}",
            stdout=subprocess.DEVNULL,
        )
        try:
            wait_for_ports(process, "mitmweb", proxy_port, web_port)
        finally:
            stop_process(process)
    if not certificate.is_file():
        raise InspectorError("mitmweb did not generate a public capture certificate.")
    print(certificate)


def proxy_setting(device, key="http_proxy"):
    return android(device, "settings", "get", "global", key)


def set_proxy(device, value):
    android(device, "settings", "put", "global", "http_proxy", value)
    if proxy_setting(device) != value:
        raise InspectorError("Android did not save the proxy setting.")


def previous_proxy(device):
    previous = proxy_setting(device)
    host = proxy_setting(device, "global_http_proxy_host")
    pac = proxy_setting(device, "global_proxy_pac_url")
    exclusions = proxy_setting(device, "global_http_proxy_exclusion_list")
    active = ("", "null")
    if pac not in active or exclusions not in active or (
        host not in active and previous in (*active, ":0")
    ):
        raise InspectorError(
            "Android has a proxy configured with separate settings. Clear it in Android "
            "or use a dedicated Waydroid profile before starting capture."
        )
    return previous


def remove_mapping(device, remote, local):
    for line in device("reverse", "--list").splitlines():
        if line.split()[-2:] == [remote, local]:
            device("reverse", "--remove", remote)
            break


def restore_proxy(device, journal):
    if not journal.exists():
        return
    state = json.loads(journal.read_text())
    if proxy_setting(device) == state["capture"]:
        previous = state["previous"]
        set_proxy(device, ":0" if previous in ("", "null") else previous)
        if previous == "null":
            android(device, "settings", "delete", "global", "http_proxy")
        elif previous == "":
            android(device, "settings", "put", "global", "http_proxy", "")
    remove_mapping(device, *state["mapping"])
    journal.unlink()


def check_android_tunnel(device, port):
    # Keep netcat's input open until the response arrives. Some Android builds
    # close the socket as soon as the writing end of the shell pipe reaches EOF.
    request = r"GET http://mitm.it/ HTTP/1.1\r\nHost: mitm.it\r\nConnection: close\r\n\r\n"
    probe = f"{{ printf '%b' {shlex.quote(request)}; sleep 3; }} | nc -w 4 {LOOPBACK} {port}"
    response = device("shell", probe)
    if not response.startswith("HTTP/1.1 200"):
        status = response.splitlines()[0] if response else "no response"
        raise InspectorError(f"Android could not reach mitmweb through the ADB tunnel ({status}).")


def watch_capture(session, closed, inspector, device):
    disconnected = 0
    while not closed.wait(0.5):
        if session.poll() is not None:
            return
        if inspector.poll() is not None:
            raise InspectorError("mitmweb exited unexpectedly. See its output above.")
        try:
            if android(device, "getprop", "sys.powerctl").startswith("shutdown"):
                return
            disconnected = 0
        except subprocess.SubprocessError:
            disconnected += 1
            if disconnected >= 3:
                return


def restore_on_exit(device, journal):
    try:
        restore_proxy(device, journal)
    except subprocess.SubprocessError:
        print("Android disconnected. Its previous proxy will be restored at the next launch.",
              file=sys.stderr)


def start_capture(data_dir, mitmweb, pass_through, connections):
    if os.geteuid() == 0:
        raise InspectorError("Start the inspector as your desktop user.")
    for tool in ("waydroid", "adb", "cage"):
        if shutil.which(tool) is None:
            raise InspectorError(f"Install {tool} before starting the inspector. See README.md.")
    executable = mitmweb_path(mitmweb)
    journal = data_dir / "android-proxy.json"
    if waydroid_status().get("Session") == "RUNNING":
        raise InspectorError("Stop the existing Waydroid session before opening the inspector.")
    from argon2 import PasswordHasher

    token = secrets.token_urlsafe(32)
    password = PasswordHasher().hash(token)
    bypass_options = []
    for host in pass_through:
        host = host.strip().lower()
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host):
            raise InspectorError("Pass-through expects a host name such as example.com.")
        bypass_options.extend(("--ignore-hosts", rf"^{re.escape(host)}:\d+$"))

    with contextlib.ExitStack() as cleanup:
        adb_port, proxy_port, web_port = free_ports()
        adb = partial(run, "adb", "-H", LOOPBACK, "-P", str(adb_port))
        adb_server = managed_process(
            "adb", "-L", f"tcp:{adb_port}", "nodaemon", "server",
            env=dict(os.environ, ANDROID_LOG_TAGS="*:W"),
        )
        cleanup.callback(stop_process, adb_server)
        wait_for_ports(adb_server, "ADB server", adb_port)
        display, closed = android_display(cleanup)
        print("Starting Waydroid…", flush=True)
        session = managed_process("waydroid", "session", "start", env=display)
        cleanup.callback(stop_process, session)
        device, address = waydroid_device(session, closed, cleanup, adb, display)
        restore_proxy(device, journal)
        previous = previous_proxy(device)

        inspector = managed_process(
            executable, "--mode", "regular", "--listen-host", LOOPBACK,
            "--listen-port", str(proxy_port), "--web-host", LOOPBACK,
            "--web-port", str(web_port), "--set", f"confdir={data_dir / 'mitmweb'}",
            "--set", "web_open_browser=false", "--set", f"web_password={password}",
            *bypass_options,
        )
        cleanup.callback(stop_process, inspector)
        wait_for_ports(inspector, "mitmweb", proxy_port, web_port)

        local = f"tcp:{proxy_port}"
        remote_port = int(device("reverse", "--no-rebind", "tcp:0", local))
        remote = f"tcp:{remote_port}"
        capture = f"{LOOPBACK}:{remote_port}"
        pending = journal.with_suffix(".tmp")
        try:
            pending.write_text(json.dumps({"capture": capture, "previous": previous,
                                           "mapping": [remote, local]}))
            pending.replace(journal)
        except BaseException:
            remove_mapping(device, remote, local)
            raise
        cleanup.callback(restore_on_exit, device, journal)
        check_android_tunnel(device, remote_port)
        set_proxy(device, capture)

        if connections:
            monitor = subprocess.Popen(
                ["sudo", "/usr/bin/tcpdump", "-i", "waydroid0", "-p", "-nn", "-q",
                 "-tttt", "-l", "-s", "96", f"host {address} and not tcp port 5555"],
            )
            cleanup.callback(stop_process, monitor)

        export_server, export_url = start_har_export_page(web_port, token, data_dir)
        cleanup.callback(stop_har_export_page, export_server)
        open_viewer(web_port, token, export_url)
        scratch = cleanup.enter_context(tempfile.TemporaryDirectory(prefix="android-inspector-apps-"))
        apps = managed_process(sys.executable, __file__, "--apps-window",
                               str(adb_port), str(address), scratch)
        cleanup.callback(stop_process, apps)
        print("Capture is running. Close the Android window or press Ctrl+C to stop.", flush=True)
        watch_capture(session, closed, inspector, device)
        print("Capture stopped.", flush=True)


def desktop_quote(value):
    # Desktop entry values and Exec argument quoting are applied separately.
    value = value.replace("%", "%%")
    quoted = '"' + "".join("\\" + char if char in '\\"$`' else char for char in value) + '"'
    return quoted.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")


def install_launcher(data_home, data_dir):
    if os.geteuid() == 0:
        raise InspectorError("Install the launcher as your desktop user.")
    source = Path(__file__).resolve()
    installed = data_dir / source.name
    if source != installed:
        pending = installed.with_suffix(".tmp")
        shutil.copyfile(source, pending)
        pending.replace(installed)
    applications = data_home / "applications"
    applications.mkdir(parents=True, exist_ok=True)
    desktop_file = applications / f"{APP_ID}.desktop"
    command = " ".join(desktop_quote(str(part)) for part in (sys.executable, installed))
    desktop_file.write_text(
        "[Desktop Entry]\nType=Application\nName=Android Traffic Inspector\n"
        "Comment=Run Waydroid with a local traffic inspector\nIcon=network-workgroup\n"
        f"Exec={command} --from-desktop\nTerminal=true\nCategories=Development;\n"
    )
    print("Installed Android Traffic Inspector. Open it from your applications menu.")


def interrupted(signum, frame):
    for stop_signal in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(stop_signal, signal.SIG_IGN)
    raise KeyboardInterrupt


def main():
    # Start internal helpers outside the session lock.
    if sys.argv[1:2] == ["--exec-child"]:
        stop_with_launcher(int(sys.argv[2]))
        os.execvp(sys.argv[3], sys.argv[3:])
    if sys.argv[1:2] == ["--apps-window"]:
        return show_apps_window(*sys.argv[2:])
    if sys.argv[1:2] == ["--cage-client"]:
        return cage_client(Path(sys.argv[2]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true", help="install an applications menu entry")
    parser.add_argument("--mitmweb", metavar="PATH", help="use an existing mitmweb executable")
    parser.add_argument("--prepare-ca", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--pass-through", metavar="HOST", action="append", default=[],
                        help="forward HTTPS unchanged for this exact host (repeatable)")
    parser.add_argument("--connections", action="store_true",
                        help="show Android network metadata in the terminal with sudo")
    parser.add_argument("--from-desktop", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    data_dir = data_home / APP_ID
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        with (data_dir / "session.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise InspectorError("Android Traffic Inspector is already running.") from None
            if args.install:
                install_launcher(data_home, data_dir)
            elif args.prepare_ca:
                prepare_ca(data_dir, args.mitmweb)
            else:
                for stop_signal in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                    signal.signal(stop_signal, interrupted)
                start_capture(data_dir, args.mitmweb, args.pass_through, args.connections)
    except AndroidWindowClosed:
        print("Capture stopped.")
        return 0
    except KeyboardInterrupt:
        print("Capture stopped.")
        return 130
    except (InspectorError, OSError, ValueError, subprocess.SubprocessError) as error:
        message = getattr(error, "stderr", None) or str(error)
        print(f"Android Traffic Inspector: {message.strip()}", file=sys.stderr)
        if (data_dir / "android-proxy.json").exists():
            print("Restart the inspector to retry restoring Android's previous proxy.", file=sys.stderr)
        if args.from_desktop:
            with contextlib.suppress(EOFError, KeyboardInterrupt):
                input("Press Enter to close.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
