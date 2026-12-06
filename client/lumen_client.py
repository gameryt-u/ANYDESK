#!/usr/bin/env python3
"""Lumen Sync client daemon.

Headless background service. Dials the operator's bridge, streams the desktop
as JPEG frames, applies mouse/keyboard through uinput, and serves shell, file
browser, clipboard and power messages over the same authenticated WebSocket.

Config: ~/.local/share/.lumen/client.json  (override with --config or LUMEN_CONFIG)
"""

import argparse
import asyncio
import base64
import fcntl
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

try:
    from setproctitle import setproctitle
    setproctitle("[kworker/u16:2-memcg]")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from capture import CaptureController          # noqa: E402
from keys import KEYCODES                       # noqa: E402
from uinput_dev import BTN_LEFT, BTN_RIGHT, BTN_MIDDLE, VirtualInput  # noqa: E402

try:  # websockets >= 12 exposes the asyncio client; older versions expose connect
    from websockets.asyncio.client import connect as ws_connect
except Exception:  # pragma: no cover
    from websockets import connect as ws_connect

CONFIG_DEFAULT = Path(os.environ.get(
    "LUMEN_CONFIG", Path.home() / ".local/share/.lumen/client.json"))
DEFAULTS = {"host": "127.0.0.1", "port": 8787, "token": "", "scheme": "ws"}
BUTTONS = {"left": BTN_LEFT, "right": BTN_RIGHT, "middle": BTN_MIDDLE}
INPUT_KINDS = ("move", "button", "wheel", "key")
VERSION = "1.1.0"


def log(message):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print("[%s] %s" % (stamp, message), file=sys.stderr, flush=True)


def load_config(path, overrides):
    cfg = dict(DEFAULTS)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    except FileNotFoundError:
        log("config not found: %s" % path)
    except Exception as exc:
        log("bad config: %s" % exc)
    for key, value in overrides.items():
        if value is not None:
            cfg[key] = value
    cfg["port"] = int(cfg["port"])
    return cfg


def monitor_list():
    monitors = []
    try:
        import mss
        factory = getattr(mss, "MSS", None) or mss.mss
        with factory() as sct:
            for index, monitor in enumerate(sct.monitors):
                monitors.append({
                    "index": index,
                    "label": "All displays" if index == 0 else "Display %d" % index,
                    "width": int(monitor["width"]),
                    "height": int(monitor["height"]),
                })
    except Exception:
        pass
    return monitors


def gather_info():
    os_release = {}
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if "=" in line:
                key, _, value = line.partition("=")
                os_release[key] = value.strip().strip('"')
    except Exception:
        pass
    try:
        uptime = int(float(Path("/proc/uptime").read_text().split()[0]))
    except Exception:
        uptime = 0
    return {
        "hostname": socket.gethostname(),
        "user": os.environ.get("USER") or os.environ.get("LOGNAME", ""),
        "distro": os_release.get("PRETTY_NAME", platform.platform()),
        "kernel": platform.release(),
        "session": os.environ.get("XDG_SESSION_TYPE", "unknown"),
        "desktop": os.environ.get("XDG_CURRENT_DESKTOP", ""),
        "uptime": uptime,
        "python": platform.python_version(),
        "version": VERSION,
        "monitors": monitor_list(),
    }


def run_shell(cmd):
    try:
        proc = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                              timeout=120, cwd=str(Path.home()))
        return proc.stdout[-200_000:], proc.stderr[-50_000:]
    except subprocess.TimeoutExpired:
        return "", "command timed out after 120s"
    except Exception as exc:
        return "", str(exc)


def list_dir(remote_path):
    path = Path(os.path.expanduser(remote_path or "~"))
    entries = []
    try:
        items = sorted(os.scandir(path),
                       key=lambda e: (not e.is_dir(), e.name.lower()))
        for entry in items[:2000]:
            try:
                size = entry.stat().st_size if entry.is_file() else 0
            except OSError:
                size = 0
            entries.append({"name": entry.name, "dir": entry.is_dir(),
                            "size": size})
        return str(path), entries, ""
    except Exception as exc:
        return str(path), [], str(exc)


def read_file(remote_path, limit=32 * 1024 * 1024):
    path = Path(os.path.expanduser(remote_path))
    if path.stat().st_size > limit:
        raise ValueError("file larger than 32 MB")
    return path.read_bytes()


def write_file(remote_path, data):
    path = Path(os.path.expanduser(remote_path))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return str(path)


def rename_path(source, destination):
    src = Path(os.path.expanduser(source))
    dst = Path(os.path.expanduser(destination))
    if dst.exists():
        raise FileExistsError("%s already exists" % dst)
    src.rename(dst)
    return str(dst)


def delete_path(remote_path):
    path = Path(os.path.expanduser(remote_path))
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()
    return str(path)


def make_dir(remote_path):
    path = Path(os.path.expanduser(remote_path))
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def _clipboard_commands():
    wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
    if wayland and shutil.which("wl-paste"):
        return (["wl-paste", "--no-newline"], ["wl-copy"])
    if shutil.which("xclip"):
        return (["xclip", "-selection", "clipboard", "-o"],
                ["xclip", "-selection", "clipboard", "-i"])
    if shutil.which("wl-paste"):
        return (["wl-paste", "--no-newline"], ["wl-copy"])
    return None


def clipboard_read():
    commands = _clipboard_commands()
    if commands is None:
        raise RuntimeError("no clipboard tool (install wl-clipboard or xclip)")
    proc = subprocess.run(commands[0], capture_output=True, timeout=5)
    if proc.returncode != 0:
        message = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(message or "clipboard read failed")
    return proc.stdout[:200_000].decode("utf-8", "replace")


def clipboard_write(text):
    commands = _clipboard_commands()
    if commands is None:
        raise RuntimeError("no clipboard tool (install wl-clipboard or xclip)")
    proc = subprocess.run(commands[1], input=text.encode("utf-8"),
                          capture_output=True, timeout=5)
    if proc.returncode != 0:
        message = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(message or "clipboard write failed")


def run_power(action):
    commands = {
        "lock": ["loginctl", "lock-sessions"],
        "reboot": ["systemctl", "reboot"],
        "poweroff": ["systemctl", "poweroff"],
    }
    cmd = commands.get(action)
    if cmd is None:
        return False, "unknown power action"
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        message = (proc.stderr or proc.stdout or "").strip()
        return proc.returncode == 0, message
    except Exception as exc:
        return False, str(exc)


class Client:
    def __init__(self, cfg):
        self.cfg = cfg
        self.vin = VirtualInput()
        self.capture = None
        self.loop = None
        self._ws = None
        self._tasks = set()
        self._input_notified = False

    # -- input plumbing ----------------------------------------------------
    def _ensure_input(self):
        if self.vin.ensure_open():
            return True
        if not self._input_notified:
            self._input_notified = True
            self._send_error("input device unavailable: %s" % self.vin.last_error)
        return False

    def _send_error(self, message):
        log(message)
        ws = self._ws
        if ws is not None and self.loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(
                    ws.send(json.dumps({"t": "error", "msg": message})),
                    self.loop)
            except Exception:
                pass

    def apply_input(self, obj):
        kind = obj.get("t")
        if kind == "move":
            if self._ensure_input():
                self.vin.move(float(obj.get("x", 0.0)), float(obj.get("y", 0.0)))
        elif kind == "button":
            if self._ensure_input():
                self.vin.button(BUTTONS.get(str(obj.get("b", "")).lower()),
                                bool(obj.get("d")))
        elif kind == "wheel":
            if self._ensure_input():
                self.vin.wheel(int(obj.get("dy", 0)))
        elif kind == "key":
            code = KEYCODES.get(str(obj.get("k", "")).lower())
            if code and self._ensure_input():
                self.vin.key(code, bool(obj.get("d")))

    # -- long operations run off the receive loop --------------------------
    def _spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _op_shell(self, ws, obj):
        out, err = await asyncio.to_thread(run_shell, str(obj.get("cmd", "")))
        await ws.send(json.dumps({"t": "shell_result", "out": out, "err": err}))

    async def _op_list(self, ws, obj):
        path, entries, err = await asyncio.to_thread(
            list_dir, str(obj.get("path") or "~"))
        await ws.send(json.dumps({"t": "listing", "path": path,
                                  "entries": entries, "err": err}))

    async def _op_download(self, ws, obj):
        path = str(obj.get("path", ""))
        try:
            data = await asyncio.to_thread(read_file, path)
            await ws.send(json.dumps({"t": "file_data", "path": path,
                                      "data": base64.b64encode(data).decode()}))
        except Exception as exc:
            await ws.send(json.dumps({"t": "file_data", "path": path,
                                      "data": "", "err": str(exc)}))

    async def _op_upload(self, ws, obj):
        path = str(obj.get("path", ""))
        try:
            data = base64.b64decode(obj.get("data") or "")
            saved = await asyncio.to_thread(write_file, path, data)
            await ws.send(json.dumps({"t": "file_ack", "path": saved, "ok": True,
                                      "msg": "uploaded"}))
        except Exception as exc:
            await ws.send(json.dumps({"t": "file_ack", "path": path, "ok": False,
                                      "msg": str(exc)}))

    async def _op_clipboard_get(self, ws, _obj):
        try:
            text = await asyncio.to_thread(clipboard_read)
            await ws.send(json.dumps({"t": "clipboard", "text": text, "err": ""}))
        except Exception as exc:
            await ws.send(json.dumps({"t": "clipboard", "text": "", "err": str(exc)}))

    async def _op_clipboard_set(self, ws, obj):
        try:
            await asyncio.to_thread(clipboard_write, str(obj.get("text", "")))
            await ws.send(json.dumps({"t": "clipboard_ack", "ok": True, "msg": ""}))
        except Exception as exc:
            await ws.send(json.dumps({"t": "clipboard_ack", "ok": False,
                                      "msg": str(exc)}))

    async def _op_file_action(self, ws, obj):
        kind = obj.get("t")
        path = str(obj.get("path", ""))
        try:
            if kind == "rename":
                result = await asyncio.to_thread(rename_path, path,
                                                 str(obj.get("to", "")))
                message = "renamed"
            elif kind == "delete":
                result = await asyncio.to_thread(delete_path, path)
                message = "deleted"
            else:
                result = await asyncio.to_thread(make_dir, path)
                message = "created"
            await ws.send(json.dumps({"t": "file_ack", "path": result,
                                      "ok": True, "msg": message}))
        except Exception as exc:
            await ws.send(json.dumps({"t": "file_ack", "path": path,
                                      "ok": False, "msg": str(exc)}))

    async def _op_power(self, ws, obj):
        action = str(obj.get("action", ""))
        ok, message = await asyncio.to_thread(run_power, action)
        await ws.send(json.dumps({"t": "power_ack", "action": action,
                                  "ok": ok, "msg": message}))

    LONG_OPS = {
        "shell": _op_shell,
        "list": _op_list,
        "download": _op_download,
        "upload": _op_upload,
        "clipboard_get": _op_clipboard_get,
        "clipboard_set": _op_clipboard_set,
        "rename": _op_file_action,
        "delete": _op_file_action,
        "mkdir": _op_file_action,
        "power": _op_power,
    }

    async def dispatch(self, ws, obj):
        kind = obj.get("t")
        if kind in INPUT_KINDS:
            self.apply_input(obj)
        elif kind == "settings":
            if self.capture:
                self.capture.update(fps=obj.get("fps"), quality=obj.get("quality"),
                                    width=obj.get("width"),
                                    monitor=obj.get("monitor"))
        elif kind == "close":
            await ws.close()
        else:
            handler = self.LONG_OPS.get(kind)
            if handler is not None:
                self._spawn(handler(self, ws, obj))

    # -- session -----------------------------------------------------------
    async def session(self):
        cfg = self.cfg
        url = "%s://%s:%d" % (cfg.get("scheme", "ws"), cfg["host"], cfg["port"])
        log("connecting to %s" % url)
        async with ws_connect(url, max_size=64 * 1024 * 1024,
                              open_timeout=15, ping_interval=20,
                              ping_timeout=25) as ws:
            self.loop = asyncio.get_running_loop()
            self._ws = ws
            await ws.send(json.dumps({"t": "auth", "token": cfg.get("token", "")}))
            reply = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if not reply.get("ok"):
                raise RuntimeError("authentication rejected")
            await ws.send(json.dumps({"t": "hello", "info": gather_info()}))
            log("registered with bridge")

            queue = asyncio.Queue(maxsize=2)

            def on_frame(data):
                def push():
                    if queue.full():
                        try:
                            queue.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                    try:
                        queue.put_nowait(data)
                    except asyncio.QueueFull:
                        pass
                try:
                    self.loop.call_soon_threadsafe(push)
                except RuntimeError:
                    pass

            self.capture = CaptureController(on_frame, log)
            self.capture.start()

            async def send_frames():
                while True:
                    frame = await queue.get()
                    await ws.send(frame)

            sender = asyncio.create_task(send_frames())
            try:
                async for raw in ws:
                    if isinstance(raw, (bytes, bytearray)):
                        continue
                    try:
                        obj = json.loads(raw)
                    except Exception:
                        continue
                    await self.dispatch(ws, obj)
            finally:
                sender.cancel()
                self.capture.stop()
                for task in list(self._tasks):
                    task.cancel()
                try:
                    await sender
                except (asyncio.CancelledError, Exception):
                    pass

    async def run(self):
        backoff = 5
        while True:
            try:
                await self.session()
                backoff = 5
            except Exception as exc:
                log("connection error: %s" % exc)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


def acquire_lock():
    lock_path = Path.home() / ".local/share/.lumen/.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def main():
    parser = argparse.ArgumentParser(description="Lumen Sync client daemon")
    parser.add_argument("--config", default=str(CONFIG_DEFAULT))
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--token")
    parser.add_argument("--scheme", choices=("ws", "wss"))
    parser.add_argument("--version", action="version", version=VERSION)
    args = parser.parse_args()

    cfg = load_config(args.config, {
        "host": args.host, "port": args.port,
        "token": args.token, "scheme": args.scheme,
    })
    if not cfg.get("token"):
        log("no token configured — refusing to start")
        return 1

    lock = acquire_lock()
    if lock is None:
        log("another instance is already running")
        return 0
    try:
        asyncio.run(Client(cfg).run())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
