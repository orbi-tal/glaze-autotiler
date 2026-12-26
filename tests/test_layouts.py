import asyncio
import json
import os

import pytest

WIDE = (1920, 1080)
TALL = (960, 1080)


class FakeGlazeWM:
    """Fake websocket that mimics how GlazeWM tracks tiling direction.

    Direction is stored per container, and set-tiling-direction is silently
    ignored (but still reported as successful) for non-tiling windows.
    """

    def __init__(self):
        self.containers = {}
        self.focused = None
        self.outgoing = asyncio.Queue()
        self.sent_commands = []

    def add(self, name, size, direction="horizontal", state="tiling"):
        self.containers[name] = {
            "type": "window",
            "id": name,
            "width": size[0],
            "height": size[1],
            "state": {"type": state},
            "direction": direction,
        }

    def direction(self, name):
        return self.containers[name]["direction"]

    def focus(self, name):
        self.focused = name
        self.emit("focus_changed", focusedContainer=dict(self.containers[name]))

    def emit(self, event_type, **data):
        message = {
            "messageType": "event_subscription",
            "data": {"eventType": event_type, **data},
            "success": True,
        }
        self.outgoing.put_nowait(json.dumps(message))

    async def recv(self):
        return await self.outgoing.get()

    async def send(self, message):
        self.sent_commands.append(message)
        data, success = None, True
        words = message.split()
        if message == "query focused":
            success = self.focused is not None
            data = {"focused": self.containers[self.focused]} if success else None
        elif "set-tiling-direction" in words:
            assert words[0] == "c"  # GlazeWM rejects the command without this prefix.
            target = words[words.index("--id") + 1] if "--id" in words else self.focused
            container = self.containers.get(target)
            success = container is not None
            if success and (
                container["type"] == "workspace" or container["state"]["type"] == "tiling"
            ):
                container["direction"] = words[-1]
        response = {
            "messageType": "client_response",
            "clientMessage": message,
            "data": data,
            "success": success,
        }
        self.outgoing.put_nowait(json.dumps(response))

    async def settle(self):
        await asyncio.sleep(0.05)


@pytest.fixture
def dwindle_module(tmp_path, monkeypatch):
    """Load the dwindle.py that the app actually packages."""
    from src.main import AutoTiler

    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    autotiler = AutoTiler(log_enabled=False)
    script_path = os.path.join(autotiler.scripts_dir, "dwindle.py")
    module = autotiler._load_layout_module("dwindle", script_path)
    assert module is not None, "dwindle.py failed to load"
    return module


async def run_scenario(module, wm, scenario):
    cancel_event = asyncio.Event()
    task = asyncio.create_task(module.dwindle_layout(wm, cancel_event))
    try:
        await wm.settle()
        await scenario()
        await wm.settle()
    finally:
        cancel_event.set()
        task.cancel()
        await task


async def test_direction_follows_window_shape(dwindle_module):
    wm = FakeGlazeWM()
    wm.add("wide", WIDE, direction="vertical")
    wm.add("tall", TALL)

    async def scenario():
        wm.focus("wide")
        await wm.settle()
        wm.focus("tall")

    await run_scenario(dwindle_module, wm, scenario)
    assert wm.direction("wide") == "horizontal"
    assert wm.direction("tall") == "vertical"


async def test_same_shape_on_second_screen_still_gets_direction(dwindle_module):
    """Direction is per container, so it must be set on each tall window."""
    wm = FakeGlazeWM()
    wm.add("screen1", TALL)
    wm.add("screen2", TALL)

    async def scenario():
        wm.focus("screen1")
        await wm.settle()
        wm.focus("screen2")

    await run_scenario(dwindle_module, wm, scenario)
    assert wm.direction("screen1") == "vertical"
    assert wm.direction("screen2") == "vertical"


@pytest.mark.parametrize("state", ["fullscreen", "minimized", "floating"])
async def test_non_tiling_window_does_not_affect_next_window(dwindle_module, state):
    wm = FakeGlazeWM()
    wm.add("other", WIDE, direction="vertical", state=state)
    wm.add("tiled", WIDE, direction="vertical")

    async def scenario():
        wm.focus("other")
        await wm.settle()
        wm.focus("tiled")

    await run_scenario(dwindle_module, wm, scenario)
    assert wm.direction("tiled") == "horizontal"
    assert not any("--id other" in c for c in wm.sent_commands)


async def test_stale_event_does_not_hit_newly_focused_window(dwindle_module):
    """An event for one window must not set the direction of another."""
    wm = FakeGlazeWM()
    wm.add("first", TALL)
    wm.add("second", WIDE)

    async def scenario():
        wm.focus("first")
        wm.focus("second")

    await run_scenario(dwindle_module, wm, scenario)
    assert wm.direction("second") == "horizontal"
    assert not any(c.endswith("vertical") for c in wm.sent_commands)


async def test_closing_unfocused_sibling_updates_direction(dwindle_module):
    """Focus does not change here, but the focused window grows."""
    wm = FakeGlazeWM()
    wm.add("window", TALL)

    async def scenario():
        wm.focus("window")
        await wm.settle()
        assert wm.direction("window") == "vertical"
        wm.containers["window"].update(width=WIDE[0], height=WIDE[1])
        wm.emit("window_unmanaged", unmanagedId="sibling")

    await run_scenario(dwindle_module, wm, scenario)
    assert wm.direction("window") == "horizontal"


async def test_empty_workspace_gets_direction(dwindle_module):
    wm = FakeGlazeWM()
    wm.containers["ws"] = {
        "type": "workspace",
        "id": "ws",
        "width": 1080,
        "height": 1920,
        "direction": "horizontal",
    }

    async def scenario():
        wm.focus("ws")

    await run_scenario(dwindle_module, wm, scenario)
    assert wm.direction("ws") == "vertical"
