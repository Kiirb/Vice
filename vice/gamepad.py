"""
Vice controller listener: clip with a gamepad button or button combination.

Runs next to the keyboard HotkeyListener and reads the same kind of
/dev/input/event* devices (the packaged udev uaccess rule covers both), so a
controller combo works on X11, Wayland and in the TTY, and never replaces the
keyboard hotkey.

A binding is a "+"-joined set of evdev button names, e.g. "BTN_MODE" or
"BTN_SELECT+BTN_TR". It fires when the last button of the set goes down while
the others are held on the same controller. Extra held buttons don't block it,
so holding a trigger while pressing the combo still clips.

D-pads that report as a hat axis (most Xbox-style pads) are folded into
BTN_DPAD_UP/DOWN/LEFT/RIGHT so they can be part of a combo too.

Usage:
    pads = GamepadListener()
    pads.on("BTN_SELECT+BTN_SOUTH", my_async_callback)
    await pads.start()
    combo = await pads.capture(timeout=10)   # for the Settings "record" button
    await pads.stop()
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Coroutine

import evdev
from evdev import InputDevice, ecodes

log = logging.getLogger("vice.gamepad")

AsyncCallback = Callable[[], Coroutine]

RESCAN_INTERVAL = 3.0
# Steam Input mirrors a physical pad as a virtual one, so the same press can
# arrive twice from two devices. One combo fires at most once per window.
FIRE_COOLDOWN = 1.0

# Codes that mark a device as a game controller.
_GAMEPAD_MARKERS = (ecodes.BTN_GAMEPAD, ecodes.BTN_SOUTH, ecodes.BTN_JOYSTICK, ecodes.BTN_TRIGGER)

# hat axis -> (name when negative, name when positive)
_HAT_BUTTONS = {
    ecodes.ABS_HAT0X: ("BTN_DPAD_LEFT", "BTN_DPAD_RIGHT"),
    ecodes.ABS_HAT0Y: ("BTN_DPAD_UP", "BTN_DPAD_DOWN"),
}

# evdev gives several names for one code (BTN_A/BTN_GAMEPAD/BTN_SOUTH). Pick
# the positional one so a stored combo means the same button on every pad.
_PREFERRED = (
    "BTN_SOUTH", "BTN_EAST", "BTN_NORTH", "BTN_WEST",
    "BTN_TRIGGER", "BTN_DPAD_UP", "BTN_DPAD_DOWN", "BTN_DPAD_LEFT", "BTN_DPAD_RIGHT",
)


def button_name(code: int) -> str | None:
    names = ecodes.BTN.get(code) or ecodes.KEY.get(code)
    if names is None:
        return None
    if isinstance(names, str):
        return names
    names = list(names)
    for pref in _PREFERRED:
        if pref in names:
            return pref
    return names[0]


def _canon_token(tok: str) -> str:
    """Map an alias (BTN_A, BTN_GAMEPAD) to the name button_name() emits."""
    code = ecodes.ecodes.get(tok)
    if code is None:
        return tok
    return button_name(code) or tok


def normalize_button_combo(combo: str | None) -> str:
    """Canonical, order-independent form of a controller combo."""
    tokens = {
        _canon_token(t.strip().upper())
        for t in str(combo or "").split("+")
        if t.strip()
    }
    return "+".join(sorted(tokens))


class GamepadListener:
    def __init__(self) -> None:
        self._bindings: dict[frozenset[str], list[AsyncCallback]] = {}
        self._listeners: dict[str, tuple[InputDevice, asyncio.Task]] = {}
        self._held: dict[str, set[str]] = {}
        self._last_fired: dict[frozenset[str], float] = {}
        self._supervisor: asyncio.Task | None = None
        self._running = False
        self._capture: asyncio.Future | None = None
        self._capture_peak: set[str] = set()
        # Optional: lets the daemon ignore controller combos while some app
        # is focused, same as keyboard hotkeys.
        self.suppressed: Callable[[], Coroutine] | None = None

    # ── bindings ──────────────────────────────────────────────────────
    def on(self, combo: str, callback: AsyncCallback) -> None:
        key = frozenset(t for t in normalize_button_combo(combo).split("+") if t)
        if key:
            self._bindings.setdefault(key, []).append(callback)

    def clear_bindings(self) -> None:
        self._bindings.clear()
        self._last_fired.clear()

    @property
    def connected(self) -> list[str]:
        return [dev.name for dev, _ in self._listeners.values()]

    # ── lifecycle ─────────────────────────────────────────────────────
    async def start(self) -> None:
        self._running = True
        self._attach_new(initial=True)
        self._supervisor = asyncio.create_task(self._supervise())

    async def stop(self) -> None:
        self._running = False
        if self._supervisor:
            self._supervisor.cancel()
            self._supervisor = None
        if self._capture and not self._capture.done():
            self._capture.cancel()
        tasks = []
        for dev, task in self._listeners.values():
            task.cancel()
            tasks.append(task)
            _close_quietly(dev)
        await asyncio.gather(*tasks, return_exceptions=True)
        self._listeners.clear()
        self._held.clear()

    async def _supervise(self) -> None:
        try:
            while self._running:
                await asyncio.sleep(RESCAN_INTERVAL)
                for path, (dev, task) in list(self._listeners.items()):
                    if task.done():
                        _close_quietly(dev)
                        del self._listeners[path]
                        self._held.pop(path, None)
                self._attach_new()
        except asyncio.CancelledError:
            pass

    def _attach_new(self, initial: bool = False) -> None:
        for dev in find_gamepads(skip_paths=set(self._listeners)):
            log.info(
                "Listening for controller buttons on %s (%s)%s",
                dev.path, dev.name, "" if initial else " [hotplug]",
            )
            self._listeners[dev.path] = (dev, asyncio.create_task(self._listen(dev)))

    async def _listen(self, dev: InputDevice) -> None:
        path = dev.path
        held = self._held.setdefault(path, set())
        try:
            async for event in dev.async_read_loop():
                if not self._running:
                    break
                if event.type == ecodes.EV_KEY:
                    name = button_name(event.code)
                    if name is None or event.value == 2:  # autorepeat
                        continue
                    if event.value == 1:
                        self._press(held, name)
                    else:
                        self._release(held, name)
                elif event.type == ecodes.EV_ABS and event.code in _HAT_BUTTONS:
                    neg, pos = _HAT_BUTTONS[event.code]
                    for name, down in ((neg, event.value < 0), (pos, event.value > 0)):
                        if down and name not in held:
                            self._press(held, name)
                        elif not down and name in held:
                            self._release(held, name)
        except OSError as exc:
            log.info("Controller %s disconnected: %s", path, exc)
        except asyncio.CancelledError:
            pass
        finally:
            held.clear()
            _close_quietly(dev)

    # ── matching ──────────────────────────────────────────────────────
    def _press(self, held: set[str], name: str) -> None:
        held.add(name)
        if self._capture is not None and not self._capture.done():
            # While recording a combo, don't fire anything.
            self._capture_peak |= held
            return
        now = time.monotonic()
        for combo, callbacks in self._bindings.items():
            if name not in combo or not combo <= held:
                continue
            if now - self._last_fired.get(combo, -FIRE_COOLDOWN) < FIRE_COOLDOWN:
                continue
            self._last_fired[combo] = now
            for cb in callbacks:
                asyncio.create_task(self._fire(cb, combo))

    def _release(self, held: set[str], name: str) -> None:
        held.discard(name)
        cap = self._capture
        if cap is not None and not cap.done() and self._capture_peak:
            # The combo is whatever was held together at its fullest, taken
            # when the first button lets go.
            cap.set_result("+".join(sorted(self._capture_peak)))

    async def _fire(self, cb: AsyncCallback, combo: frozenset[str]) -> None:
        try:
            if self.suppressed is not None and await self.suppressed():
                return
            await cb()
        except Exception:
            log.exception("Controller callback for %s raised", "+".join(sorted(combo)))

    # ── capture for Settings ──────────────────────────────────────────
    async def capture(self, timeout: float = 10.0) -> str | None:
        """Wait for the next button or combo on any controller and return it,
        or None on timeout. Bound combos don't fire meanwhile."""
        if self._capture is not None and not self._capture.done():
            self._capture.cancel()
        loop = asyncio.get_running_loop()
        self._capture = fut = loop.create_future()
        self._capture_peak = set()
        try:
            return await asyncio.wait_for(fut, timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            return None
        finally:
            if self._capture is fut:
                self._capture = None
            self._capture_peak = set()


def _close_quietly(dev: InputDevice) -> None:
    try:
        dev.close()
    except Exception as exc:
        log.debug("Could not close %s: %s", getattr(dev, "path", dev), exc)


def find_gamepads(skip_paths: set[str] | None = None) -> list[InputDevice]:
    """Readable /dev/input devices that look like game controllers."""
    skip = skip_paths or set()
    found: list[InputDevice] = []
    for path in evdev.list_devices():
        if path in skip:
            continue
        try:
            dev = InputDevice(path)
        except (PermissionError, OSError):
            continue
        try:
            keys = dev.capabilities().get(ecodes.EV_KEY, [])
            if any(m in keys for m in _GAMEPAD_MARKERS):
                found.append(dev)
                continue
        except OSError:
            pass
        _close_quietly(dev)
    return found
