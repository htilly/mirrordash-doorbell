# Doorbell for MirrorDash

When someone rings, the mirror shows the doorbell camera's live picture, with a line of text above it (for
example an AI's description of who is there) and *🔔 Någon ringer på dörren* under it. When nobody rings, the
module shows nothing and takes no space.

![The doorbell card while it plays, with a made-up porch](screenshot.png)

The mirror plays the picture itself, in a window over the card, so the module needs a camera stream over
plain **http**: an MP4 stream, such as the one [go2rtc](https://github.com/AlexxIT/go2rtc) gives (go2rtc is
also built into Frigate). There is no sound.

## Setting it up

### 1. A stream the mirror can play

go2rtc serves each of its streams as MP4 at `http://<host>:1984/api/stream.mp4?src=<stream>`. Frigate starts
go2rtc but keeps its port 1984 closed, so open it in Frigate's config:

```yaml
go2rtc:
  api:
    listen: ":1984"
    allow_paths:            # without this the whole go2rtc API is open on your network
      - /api/stream.mp4     # what the mirror plays
      - /api/streams        # Frigate's go2rtc healthcheck: without it Frigate restarts go2rtc every minute
  streams:
    doorbell_mirror:        # 720p H.264 plays smoothly on a Raspberry Pi
      - ffmpeg:doorbell#video=h264#height=720
```

and publish the port in Frigate's `docker-compose.yml` (`- "1984:1984"`). `/api/streams` lists your
cameras' source addresses, keys included, to anyone on the home network; Frigate's own port 5000 shows the
same list at `/api/go2rtc/streams` unless its login is on. Then open
`http://<frigate>:1984/api/stream.mp4?src=doorbell_mirror` in a browser: it should play.

### 2. The module

Add **Doorbell** on the mirror and set **Camera Stream** to that address. Put the module in the
*Foreground* position: the picture then shows over the other cards, on black, and nothing covers it. In any other
position, give it one of its own: the picture stays where the card was when it started, so it doesn't follow
a card that other cards push around, and a wide card (50 % or more) gives the best picture. Set **Picture
Shape** to the camera's, so the card is no wider than the picture.

### 3. Home Assistant rings it

**With MQTT** (Admin → Settings → MQTT, then share the module and allow its controls): Home Assistant gets a
device *MirrorDash Doorbell* with the buttons **Show camera**, **Hide camera** and **Door opened**, the text **Text above the
picture** and **Showing**. In your doorbell automation:

```yaml
- action: button.press
  target:
    entity_id: button.mirrordash_doorbell_show_camera
- action: text.set_value
  target:
    entity_id: text.mirrordash_doorbell_text_above_the_picture
  data:
    value: "{{ description }}"
```

(Check the entity ids on the device's page.) The `rest_command` version below is called with
`data: {text: ...}` for the text.

**Without MQTT**, set an **Access Token** in the module's settings and call its address, from a
`rest_command` for example:

```yaml
rest_command:
  mirror_doorbell_show:
    url: "http://mirrordash.local/api/modules/mirrordash-doorbell/show?seconds=300"
    headers:
      X-Token: !secret mirror_doorbell_token
  mirror_doorbell_text:
    url: "http://mirrordash.local/api/modules/mirrordash-doorbell/text?t={{ text | urlencode }}"
    headers:
      X-Token: !secret mirror_doorbell_token
  mirror_doorbell_door:
    url: "http://mirrordash.local/api/modules/mirrordash-doorbell/door"
    headers:
      X-Token: !secret mirror_doorbell_token
  mirror_doorbell_hide:
    url: "http://mirrordash.local/api/modules/mirrordash-doorbell/hide"
    headers:
      X-Token: !secret mirror_doorbell_token
```

The address takes the token as the header `X-Token` (or `?token=`), `/show` an optional `?seconds=` (5 to
600) and `/text` the text as `?t=`. Without the right token it answers 403 and does nothing; with no token
set, it never does anything. A second copy of the module has its own address (`mirrordash-doorbell-2`).

A text is shown only while it rings, so send it after **Show**. It goes when the ring ends.

### When the door opens

The picture can go a while after someone opens the door (**Hide After the Door Opens**, 30 s by default, 0 for
at once). It never makes a ring longer, and does nothing when nobody rang. Three ways to tell the module:

- **Door Sensor**: the entity ID of the door's sensor (`binary_sensor.front_door`). It needs the Home Assistant
  module on the mirror with that entity and *Share with Other Modules* on. That module checks every Update
  Interval (30 s by default), so the card can go up to that much later, and a door opened and closed in between
  is missed. Only a change from closed to open counts.
- **Door opened** (MQTT): a Home Assistant automation on the door sensor presses this button. Instant.
- **`/door`** on the module's address, with the token, as above. Instant.

### The screen

The picture plays only while the card is on the screen. If the mirror's screen is off when someone rings, the
card waits and the picture starts as soon as the screen comes on: turn the screen on in the same automation
(the mirror's screen switch in Home Assistant, or its motion sensor).

## Settings

| Setting | Default | |
|---|---|---|
| Camera Stream | | An http MP4 address on your home network |
| Show For | 300 s | How long a ring shows the picture (5–600 s) |
| Text Under the Picture | Någon ringer på dörren | After a bell. Empty: none |
| Picture Shape | Wide (16:9) | Or squarer (4:3): the camera's own shape |
| Door Sensor | | A Home Assistant entity; when it opens during a ring, the picture goes |
| Hide After the Door Opens | 30 s | 0: at once |
| Access Token | | For the module's own address; empty turns it off |

## From MagicMirror

This replaces a MagicMirror module that opened go2rtc's websocket in the browser. The mirror can't do that
(it plays video itself, outside the page), hence the MP4 address. Its `/doorbell-cam/show`, `/text` and
`/hide` became `/api/modules/mirrordash-doorbell/show`, `/text` and `/hide` (with a token), or the MQTT
buttons and text. Fullscreen became a card, so the texts can show with the picture; a tap on the screen no
longer closes it (use **Hide camera**).

## License

MIT
