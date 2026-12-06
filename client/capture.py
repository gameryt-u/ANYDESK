"""Screen capture with JPEG frame output.

X11 (or XWayland): mss + Pillow, per-monitor selection supported.
KDE Wayland: ffmpeg kmsgrab -> MJPEG pipe (CAP_SYS_ADMIN; the installer uses a
dedicated ffmpeg copy so the system binary is untouched). Falls back to X11
when kmsgrab is unavailable and keeps retrying with backoff instead of dying.
"""

import glob
import io
import os
import shutil
import subprocess
import threading
import time


def refresh_session_env():
    """Recover DISPLAY / WAYLAND_DISPLAY for services started at boot.

    A lingering systemd user service starts before the graphical session, so
    the desktop environment variables are not in its environment. They become
    available once the user logs in; re-detect on every capture retry.
    """
    uid = os.getuid()
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % uid
    if os.path.isdir(runtime):
        os.environ.setdefault("XDG_RUNTIME_DIR", runtime)
        if not os.environ.get("WAYLAND_DISPLAY"):
            sockets = [candidate for candidate in
                       glob.glob(os.path.join(runtime, "wayland-*"))
                       if not candidate.endswith(".lock")]
            if sockets:
                sockets.sort(key=lambda path: os.path.getmtime(path),
                             reverse=True)
                os.environ["WAYLAND_DISPLAY"] = os.path.basename(sockets[0])
    if not os.environ.get("DISPLAY"):
        x_sockets = sorted(glob.glob("/tmp/.X11-unix/X*"))
        if x_sockets:
            os.environ["DISPLAY"] = ":" + os.path.basename(x_sockets[0])[1:]
    if not os.environ.get("XAUTHORITY"):
        candidates = []
        if os.path.isdir(runtime):
            candidates.extend(glob.glob(os.path.join(runtime, "xauth_*")))
        home_auth = os.path.join(os.path.expanduser("~"), ".Xauthority")
        if os.path.exists(home_auth):
            candidates.append(home_auth)
        if candidates:
            newest = max(candidates,
                         key=lambda path: os.path.getmtime(path))
            os.environ["XAUTHORITY"] = newest
    if not os.environ.get("XDG_SESSION_TYPE"):
        if os.environ.get("WAYLAND_DISPLAY"):
            os.environ["XDG_SESSION_TYPE"] = "wayland"
        elif os.environ.get("DISPLAY"):
            os.environ["XDG_SESSION_TYPE"] = "x11"


class CaptureController:
    def __init__(self, on_frame, on_status=None):
        self.on_frame = on_frame
        self.on_status = on_status or (lambda _msg: None)
        self._thread = None
        self._stop = None
        self._settings = (12, 60, 1600, 0)
        self._lock = threading.Lock()
        self._proc = None

    # -- lifecycle ---------------------------------------------------------
    def start(self, fps=12, quality=60, width=1600, monitor=0):
        self._settings = (max(1, min(30, int(fps))),
                          max(20, min(95, int(quality))),
                          int(width or 0),
                          max(0, int(monitor or 0)))
        self.stop()
        stop = threading.Event()
        thread = threading.Thread(target=self._loop, args=(stop,),
                                  daemon=True, name="lumen-capture")
        with self._lock:
            self._stop = stop
            self._thread = thread
        thread.start()

    def update(self, fps=None, quality=None, width=None, monitor=None):
        current = list(self._settings)
        if fps is not None:
            current[0] = fps
        if quality is not None:
            current[1] = quality
        if width is not None:
            current[2] = width
        if monitor is not None:
            current[3] = monitor
        updated = (max(1, min(30, int(current[0]))),
                   max(20, min(95, int(current[1]))),
                   int(current[2] or 0),
                   max(0, int(current[3] or 0)))
        if updated != self._settings:
            self.start(*updated)

    def stop(self):
        with self._lock:
            stop, thread = self._stop, self._thread
            self._stop, self._thread = None, None
        if stop is not None:
            stop.set()
        proc = self._proc
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        if proc is not None:
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
            self._proc = None

    def _detect(self):
        override = os.environ.get("LUMEN_CAPTURE", "auto").lower()
        if override in ("x11", "kmsgrab"):
            return override
        if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland" \
                or os.environ.get("WAYLAND_DISPLAY"):
            return "kmsgrab" if self._ffmpeg_binary() else "x11"
        return "x11"

    @staticmethod
    def _ffmpeg_binary():
        custom = os.environ.get("LUMEN_FFMPEG")
        if custom and os.path.exists(custom):
            return custom
        return shutil.which("ffmpeg")

    # -- worker loop -------------------------------------------------------
    def _loop(self, stop):
        failures = 0
        last_method = None
        while not stop.is_set():
            refresh_session_env()
            method = self._detect()
            if method != last_method:
                self.on_status("capture: %s" % method)
                last_method = method
            if method == "kmsgrab":
                self._run_kmsgrab(stop)
            else:
                self._run_x11(stop)
            if stop.is_set():
                break
            failures += 1
            delay = min(30, 3 * failures)
            if failures >= 5:
                self.on_status("capture unavailable — retrying in %ds "
                               "(check session type / dependencies)" % delay)
            stop.wait(delay)

    # -- X11 ---------------------------------------------------------------
    def _run_x11(self, stop):
        try:
            import mss
            from PIL import Image
        except Exception as exc:
            self.on_status("x11 capture unavailable: %s" % exc)
            return
        try:
            import mss
            factory = getattr(mss, "MSS", None) or mss.mss
            sct = factory()
        except Exception as exc:
            self.on_status("cannot open display: %s" % exc)
            return
        fps, quality, width, monitor_index = self._settings
        interval = 1.0 / max(1, fps)
        try:
            monitor = sct.monitors[min(monitor_index, len(sct.monitors) - 1)]
        except Exception:
            monitor = sct.monitors[0]
        previous = None
        while not stop.is_set():
            started = time.monotonic()
            try:
                shot = sct.grab(monitor)
            except Exception as exc:
                self.on_status("grab failed: %s" % exc)
                time.sleep(1.0)
                continue
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
            if width and img.width > width:
                height = max(1, int(img.height * width / img.width))
                img = img.resize((width, height), Image.BILINEAR)
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=quality)
            frame = buf.getvalue()
            # idle desktops produce identical frames; skip duplicate sends
            if frame == previous:
                time.sleep(max(0.01, interval * 0.5))
                continue
            previous = frame
            try:
                self.on_frame(frame)
            except Exception:
                break
            elapsed = time.monotonic() - started
            time.sleep(max(0.0, interval - elapsed))
        try:
            sct.close()
        except Exception:
            pass

    # -- Wayland / KMS -----------------------------------------------------
    def _run_kmsgrab(self, stop):
        binary = self._ffmpeg_binary()
        if not binary:
            self.on_status("ffmpeg missing — cannot capture on Wayland")
            return
        fps, quality, width, _monitor = self._settings
        qv = max(2, min(10, int(round(12 - quality / 10.0))))
        w = max(320, width or 1920)
        vf = "hwdownload,format=bgra,scale=w='min(iw,%d)':h=-2" % w
        cmd = [
            binary, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "kmsgrab", "-framerate", str(fps), "-i", "-",
            "-vf", vf, "-f", "image2pipe", "-c:v", "mjpeg",
            "-q:v", str(qv), "pipe:1",
        ]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
        except Exception as exc:
            self.on_status("kmsgrab spawn failed: %s" % exc)
            return
        self._proc = proc
        got_frame = False
        buffer = b""
        try:
            while not stop.is_set():
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                buffer += chunk
                while True:
                    start = buffer.find(b"\xff\xd8")
                    if start < 0:
                        if len(buffer) > 4_000_000:
                            buffer = b""
                        break
                    end = buffer.find(b"\xff\xd9", start + 2)
                    if end < 0:
                        if start > 0:
                            buffer = buffer[start:]
                        if len(buffer) > 12_000_000:
                            buffer = b""
                        break
                    frame = buffer[start:end + 2]
                    buffer = buffer[end + 2:]
                    got_frame = True
                    try:
                        self.on_frame(frame)
                    except Exception:
                        return
        finally:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass
            if self._proc is proc:
                self._proc = None
        if stop.is_set():
            return
        if not got_frame and os.environ.get("DISPLAY"):
            self.on_status("kmsgrab yielded nothing — falling back to X11")
            self._run_x11(stop)
