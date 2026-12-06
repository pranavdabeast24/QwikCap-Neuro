# QwikCap Camera (iPhone app)

Turns an iPhone into a wired document camera for QwikCap on a Mac. It talks to the Mac only through
the USB cable and saves nothing on the phone. The protocol is in
[docs/USB_CAMERA_PROTOCOL.md](../../docs/USB_CAMERA_PROTOCOL.md).

- Listens on the phone's loopback address only (127.0.0.1, port 61733). The Mac reaches it through
  `usbmuxd`, Apple's USB link to the phone. Wi-Fi, Bluetooth and other networks cannot reach it.
- The phone must trust the Mac ("Trust This Computer"), which is the pairing step.
- The camera runs only while QwikCap is connected and has started it.
- Frames and photos stay in memory and are sent as JPEGs without metadata. No photo library access,
  no files, no network or analytics code.
- The screen works like a document scanner: the camera view with the page outline the phone found
  (the same one QwikCap uses), "Page found. Hold still." or "Place a page under the camera.", and a short
  "Page sent to the Mac" flash with a light tap each time QwikCap takes a page. There are no buttons
  that save, share or export anything.
- The camera view is covered whenever the app is not in front (app switcher, Control Center, a call
  banner), so the app-switcher snapshot is blank. It is hidden while the screen is recorded, mirrored,
  AirPlayed or captured over the cable; QwikCap on the Mac still receives the pages.
- iOS does not let apps block screenshots. A screenshot taken while a form is under the camera goes to
  the Photos library like any other, so do not take screenshots on a clinic phone while scanning.
- The app declares no tracking and no collected data (`PrivacyInfo.xcprivacy`), has no background
  modes, and does not share its folder with the Files app or a computer.

## Install on your iPhone (once)

Needs Xcode on the Mac and a free Apple Account.

1. In Xcode, open **Settings › Accounts**, choose **+**, and sign in with your Apple Account.
2. Open `ios/QwikCapCamera/QwikCapCamera.xcodeproj`.
3. Select the **QwikCapCamera** target, then **Signing & Capabilities**. Set **Team** to your
   Personal Team. If Xcode says the bundle identifier is taken, change `org.qwikcap.camera` to
   something of your own, such as `org.qwikcap.camera.yourname`.
4. Plug in the iPhone, choose it as the run destination, and choose **Run** (⌘R).
5. The first time, the iPhone asks you to trust the developer: open **Settings › General ›
   VPN & Device Management**, choose your Apple Account, and choose **Trust**. Developer Mode must be on
   (**Settings › Privacy & Security › Developer Mode**).

With a free Apple Account the app works for 7 days; then choose Run in Xcode again. A free account
also allows only 3 self-built apps on a phone at once; if the install says the limit is reached, delete
one of them from the phone first. A paid Apple
Developer Program membership extends that to a year. For clinic phones, distribute it through your
organization's device management instead.

From the command line, once an account is signed in to Xcode:

```bash
cd ios/QwikCapCamera && xcodebuild -project QwikCapCamera.xcodeproj -scheme QwikCapCamera -destination 'platform=iOS,name=<your iPhone name>' -allowProvisioningUpdates DEVELOPMENT_TEAM=<team id> build
```

## Use it

1. Plug the iPhone into the Mac and open **QwikCap Camera**. It shows "Waiting for QwikCap on the Mac".
2. On the Mac, choose **Capture from camera** in QwikCap and pick **iPhone (USB cable)**.
3. Keep the app on screen. The screen stays on while QwikCap is connected. Unplugging the cable or
   leaving the app turns the camera off.

## Tests without a phone

`tests/test_ios_camera_link.py` compiles the app's protocol code for the Mac with a stand-in camera
and checks it against the protocol:

```bash
.venv/bin/python -m unittest tests.test_ios_camera_link tests.test_ios_privacy
```

`tests/test_ios_privacy.py` checks the Swift sources for logging, file, network, photo-library and
clipboard code, and checks the privacy manifest and app settings.

To check that the app compiles for a real iPhone without signing:

```bash
cd ios/QwikCapCamera && xcodebuild -project QwikCapCamera.xcodeproj -scheme QwikCapCamera -destination 'generic/platform=iOS' CODE_SIGNING_ALLOWED=NO build
```
