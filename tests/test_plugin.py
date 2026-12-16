import asyncio
import contextlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import jinja2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mirrordash_doorbell import plugin
from mirrordash_doorbell.plugin import DoorbellModule

PACKAGE = Path(plugin.__file__).parent
SCHEMA = json.loads((PACKAGE / "config_schema.json").read_text())
DEFAULTS = {key: "" if prop.get("format") == "lan-url" else prop["default"]
            for key, prop in SCHEMA["properties"].items() if "default" in prop}
STREAM = "http://camera.example.com:1984/api/stream.mp4?src=doorbell"
SV = json.loads((PACKAGE / "translations" / "sv.json").read_text())


class Video:
    """What `async with self.video_window(...)` gives: the first picture, then it ends when the test says."""

    def __init__(self, picture=True):
        self.picture = picture
        self.finished = asyncio.Event()
        self.failed, self.reason = False, ""

    async def started(self):
        return self.picture


def make(**settings):
    module = DoorbellModule({**DEFAULTS, "stream_url": STREAM, "token": "s3cret", **settings})
    module.render_template = lambda name, **context: context
    module.expose = AsyncMock()
    module.windows = []

    @contextlib.asynccontextmanager
    async def video_window(**options):
        video = Video()
        module.windows.append((options, video))
        try:
            yield video
        finally:
            video.finished.set()

    module.video_window = video_window
    return module


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(plugin, "CARD_FIRST", 0)
    monkeypatch.setattr(plugin, "RETRY", (0,))


async def settle():
    for _ in range(10):
        await asyncio.sleep(0)


def test_the_schema_declares_what_home_assistant_gets():
    assert SCHEMA["properties"]["stream_url"]["format"] == "lan-url"
    assert SCHEMA["properties"]["token"]["format"] == "password"
    assert {name for name, e in SCHEMA["exposes"].items() if e.get("control")} == {"show", "hide", "door_opened", "text"}


@pytest.mark.asyncio
async def test_nothing_shows_until_someone_rings():
    module = make()
    await module.on_shown(True)
    assert await module.render() == ""
    assert module.windows == []


@pytest.mark.asyncio
async def test_a_ring_plays_the_stream_in_the_card_without_sound():
    module = make()
    await module.on_shown(True)
    await module.on_control("show", None)
    await settle()
    options, _ = module.windows[0]
    assert options == {"url": STREAM, "output": "hdmi", "volume": 0.0, "fullscreen": False}
    shown = await module.render()
    assert shown["state"] == "playing" and shown["title"] == "Någon ringer på dörren"
    module.expose.assert_any_await("showing", True)
    await module.hide()


@pytest.mark.asyncio
async def test_hide_stops_the_picture_and_the_card_goes():
    module = make()
    await module.on_shown(True)
    await module.show()
    await settle()
    await module.on_control("hide", None)
    assert module.task is None and await module.render() == ""
    assert module.windows[0][1].finished.is_set()
    module.expose.assert_any_await("showing", False)


@pytest.mark.asyncio
async def test_the_ring_ends_by_itself(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(plugin.time, "monotonic", lambda: now[0])
    module = make(seconds=60)
    await module.show()
    assert module.ringing() and module.timeout() == 60
    now[0] += 61
    assert not module.ringing() and await module.render() == ""


@pytest.mark.asyncio
async def test_a_ring_is_never_longer_than_ten_minutes_or_shorter_than_five_seconds(monkeypatch):
    monkeypatch.setattr(plugin.time, "monotonic", lambda: 0.0)
    module = make()
    await module.show(9999)
    assert module.ringing_until == 600
    await module.show(1)
    assert module.ringing_until == 5
    await module.show()
    assert module.ringing_until == 300


@pytest.mark.asyncio
async def test_the_text_shows_above_the_picture_while_it_rings_only():
    module = make()
    await module.on_control("text", "Ignored: nobody rang")
    await module.show()
    assert (await module.render())["text"] == ""
    await module.on_control("text", "  A person   with a parcel\n")
    assert (await module.render())["text"] == "A person with a parcel"
    module.expose.assert_any_await("text", "A person with a parcel")
    await module.hide()
    await module.show()
    assert (await module.render())["text"] == ""  # a new ring starts without the last one's text


@pytest.mark.asyncio
async def test_with_the_screen_off_it_waits_and_plays_when_the_card_is_shown():
    module = make()
    await module.show()
    await settle()
    assert module.windows == []
    await module.on_shown(True)
    await settle()
    assert len(module.windows) == 1
    await module.on_shown(False)
    assert module.task is None
    await module.hide()


@pytest.mark.asyncio
async def test_a_second_ring_keeps_the_same_picture():
    module = make()
    await module.on_shown(True)
    await module.show()
    await settle()
    await module.show()
    await settle()
    assert len(module.windows) == 1
    await module.hide()


@pytest.mark.asyncio
async def test_a_stream_that_fails_says_so_and_starts_again_without_the_address_in_the_log(caplog):
    module = make(stream_url="http://user:pw@camera.example.com/api/stream.mp4")
    await module.on_shown(True)
    await module.show()
    await settle()
    _, video = module.windows[0]
    video.failed, video.reason = True, f"could not open {module.stream_url}"
    video.finished.set()
    await settle()
    assert len(module.windows) == 2  # started again
    assert "pw@" not in caplog.text and "<address>" in caplog.text
    await module.hide()


@pytest.mark.asyncio
async def test_without_a_stream_it_says_so_when_it_rings():
    module = make(stream_url="")
    await module.on_shown(True)
    await module.show()
    await settle()
    assert module.windows == [] and (await module.render())["state"] == "no_stream"


@pytest.mark.asyncio
async def test_the_preview_shows_the_ringing_card_and_never_plays():
    module = make(preview=True)
    await module.on_shown(True)
    await module.show()
    await settle()
    assert module.windows == [] and (await module.render())["state"] == "starting"


class Bus:
    def __init__(self):
        self.subscribed = {}

    def subscribe(self, event, callback):
        self.subscribed[event] = callback


@pytest.mark.asyncio
async def test_the_door_opening_ends_the_ring_after_the_chosen_seconds(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(plugin.time, "monotonic", lambda: now[0])
    module = make(after_door_seconds=20)
    await module.show()
    await module.on_control("door_opened", None)
    assert module.ringing_until == 1020
    now[0] += 21
    assert not module.ringing()


@pytest.mark.asyncio
async def test_the_door_never_makes_a_ring_longer_and_does_nothing_without_one(monkeypatch):
    monkeypatch.setattr(plugin.time, "monotonic", lambda: 0.0)
    module = make(seconds=10, after_door_seconds=60)
    await module.door_opened()
    assert not module.ringing()  # nobody rang: nothing
    await module.show()
    await module.door_opened()
    assert module.ringing_until == 10


@pytest.mark.asyncio
async def test_zero_seconds_hides_it_when_the_door_opens():
    module = make(after_door_seconds=0)
    await module.on_shown(True)
    await module.show()
    await settle()
    await module.door_opened()
    assert not module.ringing() and module.task is None
    module.expose.assert_any_await("showing", False)


@pytest.mark.asyncio
async def test_the_door_sensor_from_the_home_assistant_module_counts_only_when_it_opens(monkeypatch):
    monkeypatch.setattr(plugin.time, "monotonic", lambda: 0.0)
    bus = Bus()
    module = make(door_sensor="binary_sensor.front_door", after_door_seconds=15, event_bus=bus)
    on_state = bus.subscribed["mirrordash_homeassistant.binary_sensor.front_door"]
    await module.show()
    await on_state({"state": "on", "name": "Front door", "kind": "door"})  # first word: open already, not a change
    assert module.ringing_until == 300
    await on_state({"state": "off"})
    await on_state({"state": "unavailable"})  # says nothing about the door
    await on_state({"state": "on"})
    assert module.ringing_until == 15
    await on_state({"state": "on"})  # the same state again, at the next update
    assert module.ringing_until == 15


def test_no_door_sensor_no_subscription():
    bus = Bus()
    make(event_bus=bus)
    assert bus.subscribed == {}


def client(module):
    app = FastAPI()
    app.include_router(module.router)
    return TestClient(app)


def test_the_address_needs_the_token():
    module = make()
    http = client(module)
    assert http.get("/show").status_code == 403
    assert http.get("/show", params={"token": "wrong"}).status_code == 403
    assert not module.ringing()
    assert http.get("/show", params={"token": "s3cret", "seconds": 30}).json() == {"ok": True}
    assert module.ringing()
    assert http.post("/text", params={"t": "Mail carrier"}, headers={"X-Token": "s3cret"}).status_code == 200
    assert module.text == "Mail carrier"
    assert http.get("/door", params={"token": "wrong"}).status_code == 403
    assert http.get("/door", params={"token": "s3cret"}).status_code == 200
    assert module.ringing()  # still: the default is 30 seconds after the door
    assert http.get("/hide", params={"token": "s3cret"}).status_code == 200
    assert not module.ringing()


def test_without_a_token_set_the_address_does_nothing():
    module = make(token="")
    assert client(module).get("/show", params={"token": ""}).status_code == 403
    assert not module.ringing()


def render(**context):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(PACKAGE / "templates"), autoescape=True)
    return env.get_template("widget.html").render(translations=SV, show_header=False, heading="", **context)


def test_the_card_has_the_picture_window_and_the_texts():
    html = render(state="starting", title="🔔 Någon ringer på dörren", text="En person med ett paket")
    assert "data-video-window" in html and "Ansluter till kameran" in html
    assert html.index("En person med ett paket") < html.index("data-video-window") < html.index("Någon ringer")
    playing = render(state="playing", title="", text="")
    assert "Ansluter" not in playing and 'class="db__title"' not in playing and 'class="db__text"' not in playing
    assert "Kameran svarar inte" in render(state="failed", title="x", text="")
    missing = render(state="no_stream", title="x", text="")
    assert "data-video-window" not in missing and "Ingen kameraström" in missing


def test_the_bell_is_drawn_and_not_an_emoji():
    assert make(title="🔔 Någon ringer").title == "Någon ringer"  # saved when the default had the emoji
    assert "🔔" not in SCHEMA["properties"]["title"]["default"]
    assert 'data-lucide="bell-ring"' in render(state="playing", title="Någon ringer", text="")


def test_the_picture_has_the_cameras_shape():
    assert 'class="db__screen db__screen--4-3"' in render(state="playing", title="", text="", picture_shape="4:3")
    assert 'class="db__screen"' in render(state="playing", title="", text="", picture_shape="16:9")


def test_the_text_is_escaped():
    assert "<script>" not in render(state="playing", title="", text="<script>x</script>")


def test_every_translation_has_the_same_keys():
    keys = {path.name: set(json.loads(path.read_text())) for path in (PACKAGE / "translations").glob("*.json")}
    assert len(set(map(frozenset, keys.values()))) == 1
