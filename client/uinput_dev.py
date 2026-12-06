"""Virtual input device for Linux via /dev/uinput (no external deps).

Requires write access to /dev/uinput. The installer drops a udev rule granting
that to the local user. Works under both X11 and Wayland compositors because
events enter at the evdev layer.
"""

import ctypes
import fcntl
import os
import struct
import time

EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03
EV_REP = 0x14

SYN_REPORT = 0x00
REL_WHEEL = 0x08
ABS_X = 0x00
ABS_Y = 0x01

BTN_LEFT = 0x110
BTN_RIGHT = 0x111
BTN_MIDDLE = 0x112

UINPUT_PATH = "/dev/uinput"


def _iow(nr):
    return (1 << 30) | (4 << 16) | (ord("U") << 8) | nr


def _io(nr):
    return (ord("U") << 8) | nr


UI_SET_EVBIT = _iow(100)
UI_SET_KEYBIT = _iow(101)
UI_SET_RELBIT = _iow(102)
UI_SET_ABSBIT = _iow(103)
UI_DEV_CREATE = _io(1)
UI_DEV_DESTROY = _io(2)


class _InputId(ctypes.Structure):
    _fields_ = [
        ("bustype", ctypes.c_uint16),
        ("vendor", ctypes.c_uint16),
        ("product", ctypes.c_uint16),
        ("version", ctypes.c_uint16),
    ]


class _UInputUserDev(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char * 80),
        ("id", _InputId),
        ("ff_effects_max", ctypes.c_uint32),
        ("absmax", ctypes.c_int32 * 64),
        ("absmin", ctypes.c_int32 * 64),
        ("absfuzz", ctypes.c_int32 * 64),
        ("absflat", ctypes.c_int32 * 64),
    ]


class VirtualInput:
    """uinput-backed absolute pointer + keyboard."""

    def __init__(self):
        self._fd = None
        self._last_attempt = 0.0
        self.last_error = ""

    @property
    def ready(self):
        return self._fd is not None

    def open(self):
        fd = os.open(UINPUT_PATH, os.O_WRONLY)
        try:
            for ev in (EV_KEY, EV_REL, EV_ABS, EV_REP):
                fcntl.ioctl(fd, UI_SET_EVBIT, ev)
            for code in range(1, 249):
                fcntl.ioctl(fd, UI_SET_KEYBIT, code)
            for btn in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE):
                fcntl.ioctl(fd, UI_SET_KEYBIT, btn)
            fcntl.ioctl(fd, UI_SET_RELBIT, REL_WHEEL)
            for axis in (ABS_X, ABS_Y):
                fcntl.ioctl(fd, UI_SET_ABSBIT, axis)

            dev = _UInputUserDev()
            dev.name = b"Lumen Virtual Input"
            dev.id.bustype = 0x03  # BUS_USB
            dev.id.vendor = 0x1D6B
            dev.id.product = 0x0104
            dev.id.version = 1
            dev.absmin[ABS_X] = 0
            dev.absmax[ABS_X] = 65535
            dev.absmin[ABS_Y] = 0
            dev.absmax[ABS_Y] = 65535
            os.write(fd, bytes(dev))
            fcntl.ioctl(fd, UI_DEV_CREATE)
        except Exception:
            os.close(fd)
            raise
        self._fd = fd
        self._last_attempt = time.monotonic()
        time.sleep(0.15)

    def ensure_open(self):
        if self._fd is not None:
            return True
        if time.monotonic() - self._last_attempt < 5.0:
            return False
        try:
            self.open()
            return True
        except OSError as exc:
            self.last_error = str(exc)
            self._last_attempt = time.monotonic()
            return False

    def _write(self, etype, code, value):
        os.write(self._fd, struct.pack("llHHi", 0, 0, etype, code, value))

    def _sync(self):
        self._write(EV_SYN, SYN_REPORT, 0)

    def move(self, x, y):
        if self._fd is None:
            return
        self._write(EV_ABS, ABS_X, int(max(0.0, min(1.0, x)) * 65535))
        self._write(EV_ABS, ABS_Y, int(max(0.0, min(1.0, y)) * 65535))
        self._sync()

    def button(self, code, pressed):
        if self._fd is None or code is None:
            return
        self._write(EV_KEY, code, 1 if pressed else 0)
        self._sync()

    def key(self, code, pressed):
        if self._fd is None or code is None:
            return
        self._write(EV_KEY, code, 1 if pressed else 0)
        self._sync()

    def wheel(self, steps):
        if self._fd is None or not steps:
            return
        self._write(EV_REL, REL_WHEEL, int(steps))
        self._sync()

    def close(self):
        if self._fd is None:
            return
        try:
            fcntl.ioctl(self._fd, UI_DEV_DESTROY)
        except OSError:
            pass
        try:
            os.close(self._fd)
        except OSError:
            pass
        self._fd = None
