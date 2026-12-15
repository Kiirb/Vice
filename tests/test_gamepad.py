import asyncio
import unittest

from evdev import InputEvent, ecodes

from vice.config import normalize_controller_combo
from vice.gamepad import GamepadListener, normalize_button_combo


def _btn(name: str, value: int) -> InputEvent:
    return InputEvent(0, 0, ecodes.EV_KEY, ecodes.ecodes[name], value)


def _hat(axis: str, value: int) -> InputEvent:
    return InputEvent(0, 0, ecodes.EV_ABS, ecodes.ecodes[axis], value)


class _FakePad:
    def __init__(self, path: str, events) -> None:
        self.path = path
        self.name = f"pad-{path}"
        self._events = list(events)

    async def async_read_loop(self):
        for ev in self._events:
            yield ev
        while True:
            await asyncio.sleep(3600)
            yield  # pragma: no cover

    def close(self) -> None:
        pass


async def _run(listener: GamepadListener, pads) -> None:
    listener._running = True
    tasks = [asyncio.create_task(listener._listen(p)) for p in pads]
    await asyncio.sleep(0.05)
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


class NormalizeTests(unittest.TestCase):
    def test_order_case_and_aliases_collapse(self) -> None:
        self.assertEqual(normalize_button_combo("btn_tr + BTN_A"), "BTN_SOUTH+BTN_TR")
        self.assertEqual(normalize_button_combo("BTN_SOUTH+BTN_TR"), "BTN_SOUTH+BTN_TR")

    def test_unset_is_none(self) -> None:
        self.assertIsNone(normalize_controller_combo(""))
        self.assertIsNone(normalize_controller_combo(None))
        self.assertEqual(normalize_controller_combo("BTN_MODE"), "BTN_MODE")


class MatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_combo_fires_once_when_completed(self) -> None:
        listener = GamepadListener()
        fired = []

        async def cb() -> None:
            fired.append(1)

        listener.on("BTN_SELECT+BTN_SOUTH", cb)
        await _run(listener, [_FakePad("/p0", [
            _btn("BTN_SOUTH", 1), _btn("BTN_SOUTH", 0),     # alone: nothing
            _btn("BTN_SELECT", 1), _btn("BTN_SOUTH", 1),    # combo: fire
        ])])
        self.assertEqual(fired, [1])

    async def test_extra_held_buttons_do_not_block(self) -> None:
        listener = GamepadListener()
        fired = []

        async def cb() -> None:
            fired.append(1)

        listener.on("BTN_MODE", cb)
        await _run(listener, [_FakePad("/p0", [_btn("BTN_TR2", 1), _btn("BTN_MODE", 1)])])
        self.assertEqual(fired, [1])

    async def test_hat_dpad_counts_as_buttons(self) -> None:
        listener = GamepadListener()
        fired = []

        async def cb() -> None:
            fired.append(1)

        listener.on("BTN_SELECT+BTN_DPAD_DOWN", cb)
        await _run(listener, [_FakePad("/p0", [_btn("BTN_SELECT", 1), _hat("ABS_HAT0Y", 1)])])
        self.assertEqual(fired, [1])

    async def test_mirrored_virtual_pad_does_not_double_fire(self) -> None:
        listener = GamepadListener()
        fired = []

        async def cb() -> None:
            fired.append(1)

        listener.on("BTN_MODE", cb)
        events = [_btn("BTN_MODE", 1)]
        await _run(listener, [_FakePad("/p0", events), _FakePad("/p1", events)])
        self.assertEqual(fired, [1])

    async def test_combo_split_across_pads_does_not_fire(self) -> None:
        listener = GamepadListener()
        fired = []

        async def cb() -> None:
            fired.append(1)

        listener.on("BTN_SELECT+BTN_START", cb)
        await _run(listener, [
            _FakePad("/p0", [_btn("BTN_SELECT", 1)]),
            _FakePad("/p1", [_btn("BTN_START", 1)]),
        ])
        self.assertEqual(fired, [])

    async def test_suppressed_skips_callback(self) -> None:
        listener = GamepadListener()
        fired = []

        async def cb() -> None:
            fired.append(1)

        async def yes() -> bool:
            return True

        listener.suppressed = yes
        listener.on("BTN_MODE", cb)
        await _run(listener, [_FakePad("/p0", [_btn("BTN_MODE", 1)])])
        self.assertEqual(fired, [])

    async def test_capture_returns_fullest_combo_and_does_not_fire(self) -> None:
        listener = GamepadListener()
        fired = []

        async def cb() -> None:
            fired.append(1)

        listener.on("BTN_SELECT+BTN_TR", cb)
        listener._running = True
        cap = asyncio.create_task(listener.capture(timeout=1))
        await asyncio.sleep(0)
        held: set[str] = set()
        listener._press(held, "BTN_SELECT")
        listener._press(held, "BTN_TR")
        listener._release(held, "BTN_TR")
        self.assertEqual(await cap, "BTN_SELECT+BTN_TR")
        self.assertEqual(fired, [])

    async def test_capture_times_out(self) -> None:
        listener = GamepadListener()
        self.assertIsNone(await listener.capture(timeout=0.01))


if __name__ == "__main__":
    unittest.main()
