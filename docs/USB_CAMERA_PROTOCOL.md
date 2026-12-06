# Wired iPhone camera protocol (v1)

This is the contract between the **QwikCap Camera** iPhone app (`ios/QwikCapCamera`) and the Mac app
(`phone_camera.py`). Both sides are built against this file. Change it first, then both sides.

## Rules: cable only, nothing kept

- The phone and the Mac talk only over the USB cable, through `usbmuxd`, Apple's USB channel to the phone
  (the one Xcode and Finder use). No Wi-Fi, Bluetooth, internet or Apple account service is involved.
- The phone app listens on **127.0.0.1 port 61733 only** (loopback). Nothing on Wi-Fi or another network
  can reach it. USB connections from `usbmuxd` arrive on loopback.
- The Mac connects only to devices that `usbmuxd` lists with `ConnectionType` equal to `"USB"`.
  It ignores network-paired devices and never connects by IP address.
- Pairing is the iPhone's own "Trust This Computer" pairing. `usbmuxd` refuses phones that have not
  trusted this Mac.
- The phone app writes nothing to storage and never touches the photo library. Frames and photos exist only
  in memory until they are sent. The app has no network, Photos or analytics code.
- The camera runs only while a Mac is connected and has sent `start`. It stops when the cable is
  unplugged, the Mac disconnects or sends `stop`, or the app leaves the screen.
- Only one Mac connection at a time. A second connection gets an error `busy` as soon as it opens
  (before any `hello`) and is closed.

## usbmuxd (Mac side)

Unix socket `/var/run/usbmuxd`. Each message has a 16-byte little-endian header: total length
(header included), version `1`, message type `8` (plist), tag. Then an XML plist body.

- `{"MessageType": "ListDevices", "ClientVersionString": "qwikcap", "ProgName": "qwikcap"}` returns
  `{"DeviceList": [{"DeviceID": int, "Properties": {"ConnectionType": "USB", ...}}]}`.
- `{"MessageType": "Connect", "DeviceID": id, "PortNumber": port, "ClientVersionString": "qwikcap", "ProgName": "qwikcap"}`.
  `PortNumber` is the port in network byte order read as a little-endian integer:
  `struct.unpack("<H", struct.pack(">H", 61733))[0]`.
  The reply is `{"MessageType": "Result", "Number": n}`. `0` means connected: from then on the same socket
  is a raw byte stream to the phone app. `3` means refused: the app is not open on the phone.
  Any other number is an error.

## Messages (both directions)

Every message is:

1. 4 bytes: length `H` of the JSON header, unsigned big-endian, `1 ≤ H ≤ 65536`.
2. `H` bytes: a UTF-8 JSON object.
3. If the object has `"size": n` (integer, `0 ≤ n ≤ 41943040`), exactly `n` bytes of payload follow
   (always a JPEG). No `size`, no payload.

A reader closes the connection on a header outside those bounds or invalid JSON.

Quads (page outlines) are four `[x, y]` points, normalized 0–1, origin top-left of the image, in the order
top-left, top-right, bottom-right, bottom-left. `null` when no page is seen. Detected on the phone with
Vision's document segmentation, confidence 0.5 or more.

Images are sent upright for a phone in portrait orientation: width is the short side. The Mac's Rotate
button fixes pages placed sideways.

## Mac → phone commands

| Command | Reply |
|---|---|
| `{"cmd": "hello", "version": 1}` | `{"event": "hello", "version": 1, "app": "QwikCap Camera", "appVersion": "1.0", "model": "iPhone 16e"}` |
| `{"cmd": "start", "previewWidth": 960, "fps": 5}` | `{"event": "started", "videoWidth": 3024, "videoHeight": 4032, "photoWidth": 6048, "photoHeight": 8064}` then preview frames |
| `{"cmd": "grab"}` | `{"event": "grabbed", "size": n, "width": w, "height": h, "quad": q}` + JPEG |
| `{"cmd": "capture"}` | `{"event": "captured", "size": n, "width": w, "height": h, "quad": q}` + JPEG |
| `{"cmd": "stop"}` | `{"event": "stopped"}`. The camera turns off; the connection stays open for a later `start`. |
| `{"cmd": "ping"}` | `{"event": "pong"}` |

- `hello` must be the first command. A different `version` gets error `version`, then the phone closes.
  Before `hello`, the phone sends nothing except that `busy` error. Any other command first gets error
  `command` and the connection is closed.
- `model` is the hardware model name only, never the phone's user-given name.
- `start`: `previewWidth` 160–1600 (default 960), `fps` 1–10 (default 5). Sent again while running, it
  only changes those values. The phone picks the largest 4:3 video format up to 4032×3024 that runs at
  15 fps or more (otherwise the best preset) and reports the portrait size.
- Preview frames: `{"event": "frame", "size": n, "width": w, "height": h, "quad": q}` + JPEG, at most `fps`
  per second, width at most `previewWidth`, JPEG quality 0.6. The phone drops a preview frame rather than
  queue one behind a frame still being sent.
- `grab` returns the **next** full-resolution video frame after the request: a frame from the live
  stream, not a photo. JPEG quality 0.92. Never dropped.
- `capture` takes a still photo at the largest size the camera offers, kept in memory only. JPEG.
- `grab` and `capture` need a running camera and one request at a time. Otherwise error `capture`.
- A `grab` that gets no frame within 5 s (for example while the camera is interrupted) fails with error
  `capture`. `stop` fails a pending `grab` or `capture` with error `capture` before replying `stopped`.
- Payloads always hold a JPEG; a `size` of 0 is valid framing but an invalid image.

## Phone → Mac events

Besides the replies above:

- `{"event": "error", "code": c, "message": m}`. Codes: `version`, `busy`, `command` (unknown or invalid
  command), `permission` (camera access is off on the phone), `camera` (camera failed to start),
  `capture` (grab or capture failed or not allowed now). `message` is plain language for the Mac
  user, at most 300 characters.
- `{"event": "interrupted", "reason": r}`: the camera paused (the app left the screen, another app took the
  camera, or the phone is too hot). `reason` is plain language.
- `{"event": "resumed"}`: the camera runs again after an interruption.

## Timeouts (Mac side)

- `hello` reply 5 s, `start` 20 s (includes the first-run camera prompt on the phone), `grab` 10 s,
  `capture` 15 s, `stop` 5 s.
- End of stream or a reset means the cable was unplugged or the app closed: report
  "The iPhone was disconnected. Plug in the cable and open QwikCap Camera."
