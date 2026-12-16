import asyncio
import contextlib
import hmac
import logging
import time

from fastapi import APIRouter, Header, HTTPException, Query  # on the mirror already: not in pyproject's dependencies

logger = logging.getLogger("mirrordash.modules.mirrordash_doorbell")

MAX_SECONDS = 600  # the longest a ring may keep the picture up, whatever the caller asks
TEXT_LIMIT = 300  # characters of the text above the picture (Home Assistant's own text entity holds 255)
RETRY = (2, 5, 10, 30)  # seconds before a stream that ended or failed is started again
CARD_FIRST = 1  # seconds the card gets on the page before the mirror asks where its picture goes
OPEN_STATES = {"on", "open", "true", "unlocked"}  # a door sensor's states for open, as Home Assistant has them


class DoorbellModule:
    """Nothing on the screen until someone rings. Then a card with the camera's live picture (the mirror plays it
    in a window over the card) and a line of text, for as long as the ring says or until it is hidden.

    A ring comes from Home Assistant: its buttons and text over MQTT (config_schema.json's "exposes", once the
    owner shares the module), or the module's own address with the Token setting."""

    def __init__(self, config):
        self.config = config
        self.name = "mirrordash_doorbell"
        self.interval = 60
        self.changed = asyncio.Event()
        self.preview = config.get("preview", False)  # the admin page's preview: shows the card, never plays
        self.stream_url = (config.get("stream_url") or "").strip()
        self.seconds = clamp(config["seconds"])
        self.title = config["title"].removeprefix("🔔").strip()  # the card draws the bell: the mirror has no emoji font
        self.picture_shape = config["picture_shape"]
        self.token = config["token"]
        self.door_sensor = (config.get("door_sensor") or "").strip()
        self.after_door = max(0, int(config["after_door_seconds"]))
        self.door_open = None  # the sensor's last state: True open, False closed, None not heard yet

        self.ringing_until = 0.0  # time.monotonic() when the picture goes away; 0: not ringing
        self.text = ""  # the line above the picture (an AI's description), until the ring ends
        self.state = "starting"  # while ringing: "starting" (until the first picture), "playing" or "failed"
        self.shown = False  # the mirror: the card is on the screen (the screen on, not hidden by a schedule)
        self.task = None

        self.router = APIRouter()
        self.router.add_api_route("/show", self.on_show, methods=["GET", "POST"])
        self.router.add_api_route("/hide", self.on_hide, methods=["GET", "POST"])
        self.router.add_api_route("/text", self.on_text, methods=["GET", "POST"])
        self.router.add_api_route("/door", self.on_door, methods=["GET", "POST"])

        # The door sensor, as the Home Assistant module shares it ("Share with Other Modules" on that entity)
        event_bus = config.get("event_bus")
        if event_bus and self.door_sensor:
            event_bus.subscribe(f"mirrordash_homeassistant.{self.door_sensor}", self.on_door_state)

    # ── The card ──
    async def run_loop(self, broadcast_func):
        try:
            while True:
                await broadcast_func(self.name, await self.render())
                self.changed.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.changed.wait(), self.timeout())
                if self.ringing_until and time.monotonic() >= self.ringing_until:
                    await self.hide()
        except asyncio.CancelledError:
            await self.stop()
            raise

    def timeout(self) -> float:
        """Until the next minute, or until the ring ends if that is sooner."""
        if self.ringing_until:
            return max(0.0, min(self.interval, self.ringing_until - time.monotonic()))
        return self.interval

    async def render(self) -> str:
        """Nothing (the card takes no space) while nobody rings; the preview always shows the ringing card."""
        if not (self.ringing() or self.preview):
            return ""
        if not self.stream_url:
            state = "no_stream"
        else:
            state = "starting" if self.preview else self.state
        return self.render_template("widget.html", state=state, title=self.title, text=self.text,
                                    picture_shape=self.picture_shape, preview=self.preview)

    def ringing(self) -> bool:
        return self.ringing_until > time.monotonic()

    # ── A ring, and its end ──
    async def show(self, seconds: int | None = None):
        """Someone rang: the card for this long (the Seconds setting when not given). A second ring while it
        shows starts the time over and keeps the picture playing."""
        self.ringing_until = time.monotonic() + (clamp(seconds) if seconds else self.seconds)
        await self.share("showing", True)
        if not (self.task and not self.task.done()):
            self.state = "starting"
            if self.shown and self.stream_url and not self.preview:
                self.task = asyncio.create_task(self.keep_playing())
        self.changed.set()

    async def hide(self):
        """The ring is over: the picture stops and the card goes."""
        self.ringing_until = 0.0
        self.text = ""
        await self.stop()
        await self.share("showing", False)
        self.changed.set()

    async def door_opened(self):
        """Someone opened the door: the card goes the Hide After the Door Opens setting later (at once with 0),
        unless the ring ends sooner. Nothing when nobody rings."""
        if not self.ringing():
            return
        if self.after_door == 0:
            await self.hide()
            return
        self.ringing_until = min(self.ringing_until, time.monotonic() + self.after_door)
        self.changed.set()

    async def on_door_state(self, data):
        """The Home Assistant module's event for the door sensor, sent at every update of it (the same state
        again and again): only a change from closed to open counts, so a door left open doesn't end every ring."""
        state = str((data or {}).get("state", "")).lower() if isinstance(data, dict) else ""
        if state in ("unavailable", "unknown", ""):
            return
        is_open = state in OPEN_STATES
        was_open, self.door_open = self.door_open, is_open
        if is_open and was_open is False:
            await self.door_opened()

    def set_text(self, text) -> None:
        """The line above the picture, while it rings (a text without a ring is dropped, as the original did)."""
        text = " ".join(str(text or "").split())[:TEXT_LIMIT]
        if text and self.ringing():
            self.text = text
            self.changed.set()

    # ── Playing ──
    async def on_shown(self, shown: bool):
        """The mirror: the card is on the screen or not (the screen off, a schedule, privacy mode). Hidden, the
        mirror stops the picture; shown again while it still rings, it starts again."""
        self.shown = shown
        if not shown:
            await self.stop()
        elif self.ringing() and self.stream_url and not self.preview and not (self.task and not self.task.done()):
            self.state = "starting"
            self.task = asyncio.create_task(self.keep_playing())
        self.changed.set()

    async def stop(self):
        """Leave the video block: the mirror ends the player and takes the window away."""
        task, self.task = self.task, None
        if task and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def keep_playing(self):
        """The picture while it rings and the card is shown: started again when the stream ends or fails."""
        tries = 0
        while self.shown and self.ringing():
            picture, failed, reason = False, True, ""
            try:
                # The mirror takes the picture's place from the page when the block starts, so the card with
                # its rectangle must be there first
                self.changed.set()
                await asyncio.sleep(CARD_FIRST)
                async with self.video_window(url=self.stream_url, output="hdmi", volume=0.0,
                                             fullscreen=False) as video:
                    picture = await video.started()
                    if picture:
                        self.state = "playing"
                        self.changed.set()
                    await video.finished.wait()
                    failed, reason = video.failed, video.reason
            except (RuntimeError, TimeoutError, ValueError) as e:  # the mirror refused the address
                reason = str(e) or type(e).__name__
            if not (self.shown and self.ringing()):
                return
            if picture:
                tries = 0
            if failed:
                # The address can hold a password: never in the log, whatever the reason quotes
                logger.warning(f"the camera can't be played: {reason.replace(self.stream_url, '<address>')}")
                self.state = "failed"
                self.changed.set()
            await asyncio.sleep(RETRY[min(tries, len(RETRY) - 1)])
            tries += 1

    # ── Home Assistant (MQTT) ── what config_schema.json's "exposes" declares, once the owner shares the module
    async def share(self, name: str, value):
        if hasattr(self, "expose"):
            await self.expose(name, value)

    async def on_control(self, name: str, value):
        if name == "show":
            await self.show()
        elif name == "hide":
            await self.hide()
        elif name == "door_opened":
            await self.door_opened()
        elif name == "text":
            self.set_text(value)
            await self.share("text", self.text)

    # ── The module's own address ── <api_path>/show?seconds=N, /text?t=..., /hide, /door, with the Token setting
    def check(self, token: str, x_token: str) -> None:
        """Anyone on the home network can call these, so without the right token they do nothing (and with no
        token set, never). The token as ?token= or the header X-Token."""
        given = x_token or token
        if not self.token or not hmac.compare_digest(given.encode(), self.token.encode()):
            raise HTTPException(status_code=403)

    async def on_show(self, seconds: int | None = Query(default=None), token: str = Query(default=""),
                      x_token: str = Header(default="")):
        self.check(token, x_token)
        await self.show(seconds)
        return {"ok": True}

    async def on_hide(self, token: str = Query(default=""), x_token: str = Header(default="")):
        self.check(token, x_token)
        await self.hide()
        return {"ok": True}

    async def on_text(self, t: str = Query(default=""), token: str = Query(default=""),
                      x_token: str = Header(default="")):
        self.check(token, x_token)
        self.set_text(t)
        await self.share("text", self.text)
        return {"ok": True}


    async def on_door(self, token: str = Query(default=""), x_token: str = Header(default="")):
        self.check(token, x_token)
        await self.door_opened()
        return {"ok": True}


def clamp(seconds) -> int:
    """A ring's length in seconds, from 5 to MAX_SECONDS."""
    try:
        return max(5, min(MAX_SECONDS, int(seconds)))
    except (TypeError, ValueError):
        return 300
