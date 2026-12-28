"""A tiny WebDriver client for driving headless Firefox in tests.

Only the handful of endpoints the jcast tests need, over plain HTTP to
geckodriver, so the tests have no third-party dependencies.
"""
from __future__ import annotations

import base64
import io
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
import zipfile


class WebDriverError(RuntimeError):
    pass


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def zip_dir_base64(path: str, manifest_patch=None) -> str:
    """Zip an unpacked extension directory and return it base64-encoded.

    manifest_patch, if given, is a function taking the parsed manifest dict
    and returning the dict to store instead (used to widen match patterns so
    the content script also runs on the local fake-YouTube test page).
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _dirs, files in os.walk(path):
            for name in sorted(files):
                full = os.path.join(root, name)
                rel = os.path.relpath(full, path)
                if rel == "manifest.json" and manifest_patch is not None:
                    with open(full, "r", encoding="utf-8") as f:
                        manifest = manifest_patch(json.load(f))
                    z.writestr(rel, json.dumps(manifest, indent=2))
                else:
                    z.write(full, rel)
    return base64.b64encode(buf.getvalue()).decode("ascii")


class Firefox:
    """One headless Firefox session started through geckodriver."""

    def __init__(self, prefs=None, args=None, geckodriver=None, log_path=None, headless=True):
        self.port = free_port()
        self.base = "http://127.0.0.1:%d" % self.port
        exe = geckodriver or shutil.which("geckodriver")
        if not exe:
            raise WebDriverError("geckodriver not found")
        self._log = open(log_path, "wb") if log_path else subprocess.DEVNULL
        cmd = [exe, "--port", str(self.port), "--log", "warn"]
        try:
            # Newer Firefox only lets automation open an extension's own pages
            # (its settings, its popup) when this is given.
            if "--allow-system-access" in subprocess.run([exe, "--help"], capture_output=True, text=True, timeout=20).stdout:
                cmd.append("--allow-system-access")
        except (OSError, subprocess.SubprocessError):
            pass
        self.proc = subprocess.Popen(cmd, stdout=self._log, stderr=subprocess.STDOUT)
        self.session = None
        self._wait_ready()
        ff_args = list(args or [])
        if headless:
            ff_args.insert(0, "-headless")
        all_prefs = {
            # Never make a sound or nag during tests.
            "media.volume_scale": "0.0",
            "media.autoplay.default": 0,
            "media.autoplay.blocking_policy": 0,
            "media.autoplay.block-webaudio": False,
            "browser.shell.checkDefaultBrowser": False,
            "browser.aboutConfig.showWarning": False,
            "datareporting.policy.dataSubmissionEnabled": False,
            "datareporting.healthreport.uploadEnabled": False,
            "toolkit.telemetry.reportingpolicy.firstRun": False,
            "app.update.enabled": False,
            "browser.startup.homepage_override.mstone": "ignore",
            "startup.homepage_welcome_url": "about:blank",
            "browser.tabs.warnOnClose": False,
            "xpinstall.signatures.required": False,
        }
        all_prefs.update(prefs or {})
        caps = {"capabilities": {"alwaysMatch": {
            "browserName": "firefox",
            "moz:firefoxOptions": {"args": ff_args, "prefs": all_prefs},
        }}}
        res = self._req("POST", "/session", caps)
        self.session = res["sessionId"]
        self.capabilities = res.get("capabilities", {})

    # -- plumbing ---------------------------------------------------------
    def _wait_ready(self):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(self.base + "/status", timeout=2) as r:
                    if json.load(r)["value"].get("ready"):
                        return
            except (urllib.error.URLError, ConnectionError, OSError):
                pass
            if self.proc.poll() is not None:
                raise WebDriverError("geckodriver exited with %s" % self.proc.returncode)
            time.sleep(0.1)
        raise WebDriverError("geckodriver did not become ready")

    def _req(self, method, path, body=None, timeout=120):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)["value"]
        except urllib.error.HTTPError as e:
            try:
                detail = json.load(e)["value"]
                msg = "%s: %s" % (detail.get("error"), detail.get("message"))
            except Exception:
                msg = str(e)
            raise WebDriverError(msg) from None

    def _s(self, method, path, body=None, timeout=120):
        return self._req(method, "/session/%s%s" % (self.session, path), body, timeout)

    # -- commands ---------------------------------------------------------
    def install_addon(self, b64_xpi: str, temporary=True) -> str:
        return self._s("POST", "/moz/addon/install", {"addon": b64_xpi, "temporary": temporary})

    def get(self, url: str):
        self._s("POST", "/url", {"url": url})

    def url(self) -> str:
        return self._s("GET", "/url")

    def title(self) -> str:
        return self._s("GET", "/title")

    def js(self, script: str, *args, timeout=120):
        """Run script in the page (function body; use `return`)."""
        return self._s("POST", "/execute/sync", {"script": script, "args": list(args)}, timeout)

    def js_async(self, script: str, *args, timeout=120):
        """Run script whose last argument is a completion callback."""
        return self._s("POST", "/execute/async", {"script": script, "args": list(args)}, timeout)

    def set_timeouts(self, script_ms=60000, page_load_ms=60000):
        self._s("POST", "/timeouts", {"script": script_ms, "pageLoad": page_load_ms})

    def set_window(self, width: int, height: int):
        self._s("POST", "/window/rect", {"width": width, "height": height})

    def new_tab(self) -> str:
        return self._s("POST", "/window/new", {"type": "tab"})["handle"]

    def switch(self, handle: str):
        self._s("POST", "/window", {"handle": handle})

    def handle(self) -> str:
        return self._s("GET", "/window")

    def handles(self):
        return self._s("GET", "/window/handles")

    def click_at(self, x: int, y: int):
        """A real pointer click at viewport coordinates (reaches into closed shadow roots)."""
        self._s("POST", "/actions", {"actions": [{
            "type": "pointer", "id": "mouse", "parameters": {"pointerType": "mouse"},
            "actions": [{"type": "pointerMove", "duration": 0, "x": int(x), "y": int(y), "origin": "viewport"},
                        {"type": "pointerDown", "button": 0}, {"type": "pause", "duration": 40},
                        {"type": "pointerUp", "button": 0}]}]})
        self._s("DELETE", "/actions")

    def press(self, key: str):
        """Press a key, delivered to whatever has focus. Use e.g. "\ue007" for Enter."""
        self._s("POST", "/actions", {"actions": [{
            "type": "key", "id": "kbd",
            "actions": [{"type": "keyDown", "value": key}, {"type": "keyUp", "value": key}]}]})
        self._s("DELETE", "/actions")

    def close_tab(self):
        self._s("DELETE", "/window")

    def screenshot(self, path: str):
        data = self._s("GET", "/screenshot")
        with open(path, "wb") as f:
            f.write(base64.b64decode(data))

    def wait(self, script: str, *args, timeout=20.0, interval=0.1, what="condition"):
        """Poll a page script until it returns something truthy."""
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                last = self.js(script, *args)
            except WebDriverError as e:
                last = "error: %s" % e
            else:
                if last:
                    return last
            time.sleep(interval)
        raise WebDriverError("timed out waiting for %s (last: %r)" % (what, last))

    def quit(self):
        try:
            if self.session:
                self._s("DELETE", "", timeout=20)
        except Exception:
            pass
        finally:
            self.session = None
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            if self._log is not subprocess.DEVNULL:
                self._log.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.quit()
