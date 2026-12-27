// Local camera helper for live document capture. Uses only Apple frameworks
// (AVFoundation, Vision, Core Image) and talks JSON lines over stdin/stdout.
// It sees built-in, USB (UVC) and Continuity Camera (iPhone) devices.
// Invocation: native_camera            (long-running; exits when stdin closes)
//
// Commands, one JSON object per line on stdin:
//   {"cmd":"list"}
//   {"cmd":"start","device":"<uniqueID>","previewWidth":960}
//   {"cmd":"capture","path":"/absolute/private/folder/capture-1.jpg"}
//   {"cmd":"grab","path":"/absolute/private/folder/frame-1.jpg"}
//   {"cmd":"stop"}
//   {"cmd":"quit"}
// Events, one JSON object per line on stdout:
//   {"event":"ready"}
//   {"event":"devices","devices":[{"id":"…","name":"…","kind":"continuity|builtin|external","wired":true|false}]}
//   {"event":"started","device":"…","photoWidth":4032,"photoHeight":3024,"videoWidth":1920,"videoHeight":1440}
//   {"event":"frame","jpeg":"<base64>","width":960,"height":720,"quad":[[x,y],[x,y],[x,y],[x,y]]|null}
//   {"event":"captured","path":"…","width":4032,"height":3024,"quad":…|null}
//   {"event":"grabbed","path":"…","width":1920,"height":1440,"quad":…|null}
//   {"event":"stopped"}
//   {"event":"error","code":"…","message":"…"}
// A quad is the detected page outline, normalized to the image with a top-left
// origin, ordered top-left, top-right, bottom-right, bottom-left.
// Preview frames stay in memory. A photo or grabbed video frame is written only
// to the path the caller chose. Messages never contain document content.
import AVFoundation
import CoreImage
import Foundation
import Vision

let outputQueue = DispatchQueue(label: "qwikcap.camera.output")

func emit(_ object: [String: Any]) {
    outputQueue.sync {
        guard let data = try? JSONSerialization.data(withJSONObject: object, options: []) else { return }
        FileHandle.standardOutput.write(data)
        FileHandle.standardOutput.write(Data([0x0A]))
    }
}

func fail(_ code: String, _ message: String) {
    emit(["event": "error", "code": code, "message": message])
}

func videoDevices() -> [AVCaptureDevice] {
    var types: [AVCaptureDevice.DeviceType] = [.builtInWideAngleCamera]
    if #available(macOS 14.0, *) {
        types += [.continuityCamera, .external]
    } else {
        types.append(.externalUnknown)
    }
    return AVCaptureDevice.DiscoverySession(deviceTypes: types, mediaType: .video, position: .unspecified).devices
}

let transportBuiltIn: Int32 = 0x626C746E // 'bltn'
let transportUSB: Int32 = 0x75736220     // 'usb '

func isContinuity(_ device: AVCaptureDevice) -> Bool {
    if #available(macOS 14.0, *), device.deviceType == .continuityCamera {
        return true
    }
    if #available(macOS 13.0, *), device.isContinuityCamera {
        return true
    }
    return false
}

func deviceKind(_ device: AVCaptureDevice) -> String {
    if isContinuity(device) {
        return "continuity"
    }
    return device.deviceType == .builtInWideAngleCamera ? "builtin" : "external"
}

/// Creates `path` owner-only (0600) from the start; never follows a link or replaces a file.
func writePrivateFile(_ data: Data, to path: String) -> Bool {
    let descriptor = open(path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
    guard descriptor >= 0 else { return false }
    var written = 0
    let complete: Bool = data.withUnsafeBytes { raw in
        guard let base = raw.baseAddress else { return raw.count == 0 }
        while written < raw.count {
            let count = write(descriptor, base + written, raw.count - written)
            if count < 0 && errno == EINTR { continue }
            if count <= 0 { return false }
            written += count
        }
        return true
    }
    Darwin.close(descriptor)
    if !complete { unlink(path) }
    return complete
}

func isWired(_ device: AVCaptureDevice) -> Bool {
    if isContinuity(device) {
        return false
    }
    let transport = device.transportType
    return transport == transportBuiltIn || transport == transportUSB
}

/// The most confident page outline in an image, or nil.
func documentQuad(_ image: CIImage) -> [[Double]]? {
    let request = VNDetectDocumentSegmentationRequest()
    let handler = VNImageRequestHandler(ciImage: image, options: [:])
    do {
        try handler.perform([request])
    } catch {
        return nil
    }
    guard let page = request.results?.first, page.confidence >= 0.5 else { return nil }
    return [page.topLeft, page.topRight, page.bottomRight, page.bottomLeft].map {
        [Double($0.x), Double(1 - $0.y)]
    }
}

final class Camera: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate, AVCapturePhotoCaptureDelegate {
    let control = DispatchQueue(label: "qwikcap.camera.control")
    private let frames = DispatchQueue(label: "qwikcap.camera.frames")
    private let context = CIContext()
    private var session: AVCaptureSession?
    private var photoOutput: AVCapturePhotoOutput?
    private var pendingPath: String?
    private var pendingGrabPath: String?
    private var grabTimeout: DispatchWorkItem?
    private var previewWidth: CGFloat = 960
    private var lastFrame = Date.distantPast
    // Only read or written on `frames`.
    private var latestFrame: CIImage?
    private var grabRequested = false

    // All methods below run on `control` unless noted.

    func handle(_ command: String, _ arguments: [String: Any]) {
        switch command {
        case "list":
            let devices: [[String: Any]] = videoDevices().map {
                ["id": $0.uniqueID, "name": $0.localizedName, "kind": deviceKind($0), "wired": isWired($0)]
            }
            emit(["event": "devices", "devices": devices])
        case "start":
            guard let identifier = arguments["device"] as? String, !identifier.isEmpty else {
                fail("command", "Choose a camera first.")
                return
            }
            let width = (arguments["previewWidth"] as? NSNumber)?.doubleValue ?? 960
            authorize { granted in
                self.control.async {
                    if granted {
                        self.start(identifier, previewWidth: CGFloat(min(max(width, 320), 1600)))
                    } else {
                        fail("permission", "Camera access is off. Allow it in System Settings > Privacy & Security > Camera, then reopen capture.")
                    }
                }
            }
        case "capture":
            guard let path = arguments["path"] as? String, path.hasPrefix("/"), path.hasSuffix(".jpg") else {
                fail("command", "The capture needs an absolute .jpg path.")
                return
            }
            capture(path)
        case "grab":
            guard let path = arguments["path"] as? String, path.hasPrefix("/"), path.hasSuffix(".jpg") else {
                fail("command", "The capture needs an absolute .jpg path.")
                return
            }
            grab(path)
        case "stop":
            stopSession()
            emit(["event": "stopped"])
        case "quit":
            stopSession()
            exit(0)
        default:
            fail("command", "Unknown camera command.")
        }
    }

    private func authorize(_ then: @escaping (Bool) -> Void) {
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized:
            then(true)
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .video, completionHandler: then)
        default:
            then(false)
        }
    }

    /// The largest picture the camera streams at 5 frames a second or more (slower formats,
    /// such as uncompressed 8 MP at 1 fps, make the live preview unusable); ties go to the
    /// faster format. Nil when the camera reports no formats.
    private func largestFormat(_ device: AVCaptureDevice) -> AVCaptureDevice.Format? {
        func area(_ format: AVCaptureDevice.Format) -> Int {
            let size = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
            return Int(size.width) * Int(size.height)
        }
        func fps(_ format: AVCaptureDevice.Format) -> Double {
            format.videoSupportedFrameRateRanges.map { $0.maxFrameRate }.max() ?? 0
        }
        let usable = device.formats.filter { fps($0) >= 5 }
        return usable.max { (area($0), fps($0)) < (area($1), fps($1)) }
    }

    private func start(_ identifier: String, previewWidth width: CGFloat) {
        stopSession()
        guard let device = videoDevices().first(where: { $0.uniqueID == identifier }) else {
            fail("device", "That camera is no longer connected.")
            return
        }
        guard isWired(device) else {
            // Continuity, network and virtual cameras are never used, even if asked for.
            fail("device", "This camera is not connected by cable. QwikCap uses wired cameras only.")
            return
        }
        let session = AVCaptureSession()
        session.beginConfiguration()
        let format = deviceKind(device) == "external" ? largestFormat(device) : nil
        if format == nil, session.canSetSessionPreset(.photo) {
            session.sessionPreset = .photo
        }
        let photo = AVCapturePhotoOutput()
        let video = AVCaptureVideoDataOutput()
        video.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
        video.alwaysDiscardsLateVideoFrames = true
        video.setSampleBufferDelegate(self, queue: frames)
        var locked = false
        do {
            let input = try AVCaptureDeviceInput(device: device)
            guard session.canAddInput(input), session.canAddOutput(photo), session.canAddOutput(video) else {
                throw NSError(domain: "QwikCapCamera", code: 1)
            }
            session.addInput(input)
            session.addOutput(photo)
            session.addOutput(video)
            if let format = format {
                // The .photo preset gives USB (UVC) document cameras only 1920x1080, so pick
                // the camera's largest picture directly (the IPEVO V4K offers 3264x2448).
                // macOS has no input-priority preset, so the session would reapply its preset
                // (1920x1080 on UVC cameras) unless the device stays locked until the session is running.
                try device.lockForConfiguration()
                locked = true
                device.activeFormat = format
            }
        } catch {
            if locked { device.unlockForConfiguration() }
            session.commitConfiguration()
            fail("start", "The camera could not be opened. Close other apps that use it and try again.")
            return
        }
        session.commitConfiguration()
        if #available(macOS 13.0, *) {
            // Ask for the camera's largest still photo, not its video size.
            let sizes = device.activeFormat.supportedMaxPhotoDimensions
            if let largest = sizes.max(by: { Int($0.width) * Int($0.height) < Int($1.width) * Int($1.height) }) {
                photo.maxPhotoDimensions = largest
            }
        }
        previewWidth = width
        frames.sync {
            lastFrame = Date.distantPast
            latestFrame = nil
            grabRequested = false
        }
        self.session = session
        photoOutput = photo
        session.startRunning()
        if locked { device.unlockForConfiguration() }
        let videoSize = CMVideoFormatDescriptionGetDimensions(device.activeFormat.formatDescription)
        var started: [String: Any] = [
            "event": "started",
            "device": identifier,
            "videoWidth": Int(videoSize.width),
            "videoHeight": Int(videoSize.height),
        ]
        if #available(macOS 13.0, *) {
            started["photoWidth"] = Int(photo.maxPhotoDimensions.width)
            started["photoHeight"] = Int(photo.maxPhotoDimensions.height)
        }
        emit(started)
    }

    private func stopSession() {
        session?.stopRunning()
        session = nil
        photoOutput = nil
        grabTimeout?.cancel()
        grabTimeout = nil
        frames.sync {
            grabRequested = false
            latestFrame = nil
        }
        if pendingPath != nil {
            pendingPath = nil
            fail("capture", "The camera stopped before the photo was taken.")
        }
        if pendingGrabPath != nil {
            pendingGrabPath = nil
            fail("capture", "The camera stopped before the photo was taken.")
        }
    }

    private func capture(_ path: String) {
        guard let photo = photoOutput, session?.isRunning == true else {
            fail("capture", "Start the camera before capturing.")
            return
        }
        guard pendingPath == nil, pendingGrabPath == nil else {
            fail("busy", "A photo is already being taken.")
            return
        }
        pendingPath = path
        let settings = photo.availablePhotoCodecTypes.contains(.jpeg)
            ? AVCapturePhotoSettings(format: [AVVideoCodecKey: AVVideoCodecType.jpeg])
            : AVCapturePhotoSettings()
        if #available(macOS 13.0, *) {
            settings.maxPhotoDimensions = photo.maxPhotoDimensions
        }
        photo.capturePhoto(with: settings, delegate: self)
    }

    private func grab(_ path: String) {
        guard session?.isRunning == true else {
            fail("capture", "Start the camera before reading a video frame.")
            return
        }
        guard pendingPath == nil, pendingGrabPath == nil else {
            fail("capture", "A capture is already in progress.")
            return
        }
        pendingGrabPath = path
        let timeout = DispatchWorkItem { [weak self] in
            guard let self, self.pendingGrabPath != nil else { return }
            self.pendingGrabPath = nil
            self.grabTimeout = nil
            self.frames.async { self.grabRequested = false }
            fail("capture", "No video frame arrived. Check the camera and try again.")
        }
        grabTimeout = timeout
        control.asyncAfter(deadline: .now() + 5, execute: timeout)
        frames.async { self.grabRequested = true }
    }

    private func finishGrab(_ image: CIImage) {
        guard let path = pendingGrabPath else { return }
        pendingGrabPath = nil
        grabTimeout?.cancel()
        grabTimeout = nil
        saveAndEmit(image: image, path: path, event: "grabbed")
    }

    private func failGrab(_ message: String) {
        guard pendingGrabPath != nil else { return }
        pendingGrabPath = nil
        grabTimeout?.cancel()
        grabTimeout = nil
        fail("capture", message)
    }

    private func saveAndEmit(image: CIImage, path: String, event: String) {
        let quad = documentQuad(image)
        guard let space = CGColorSpace(name: CGColorSpace.sRGB),
              let jpeg = context.jpegRepresentation(
                  of: image.settingProperties([:]), colorSpace: space,   // no EXIF, TIFF, GPS or maker data
                  options: [kCGImageDestinationLossyCompressionQuality as CIImageRepresentationOption: 0.92]) else {
            fail("capture", "The photo could not be encoded.")
            return
        }
        guard writePrivateFile(jpeg, to: path) else {
            fail("write", "The photo could not be saved to the private capture folder.")
            return
        }
        emit(["event": event, "path": path, "width": Int(image.extent.width),
              "height": Int(image.extent.height), "quad": quad ?? NSNull()])
    }

    // Runs on an AVFoundation queue.
    func photoOutput(_ output: AVCapturePhotoOutput, didFinishProcessingPhoto photo: AVCapturePhoto, error: Error?) {
        let data = error == nil ? photo.fileDataRepresentation() : nil
        control.async {
            guard let path = self.pendingPath else { return }
            self.pendingPath = nil
            guard let data, let source = CIImage(data: data, options: [.applyOrientationProperty: true]) else {
                fail("capture", "The camera could not take the photo. Try again.")
                return
            }
            // Bake the orientation in so the photo and its page outline share one frame.
            let image = source.transformed(by: CGAffineTransform(translationX: -source.extent.minX, y: -source.extent.minY))
            self.saveAndEmit(image: image, path: path, event: "captured")
        }
    }

    // Runs on `frames`. Sends about five scaled-down frames a second with their page outline,
    // and copies the full-resolution frame whenever a grab is requested.
    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        guard let buffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        let now = Date()
        let shouldGrab = grabRequested
        let shouldPreview = now.timeIntervalSince(lastFrame) >= 0.2
        guard shouldGrab || shouldPreview else { return }

        let full = CIImage(cvPixelBuffer: buffer)
        if shouldGrab {
            grabRequested = false
            if let cgImage = context.createCGImage(full, from: full.extent) {
                let captured = CIImage(cgImage: cgImage)
                latestFrame = captured
                control.async { self.finishGrab(captured) }
            } else {
                control.async { self.failGrab("The video frame could not be read. Try again.") }
            }
        }

        guard shouldPreview else { return }
        lastFrame = now
        var image = full
        let scale = min(1, previewWidth / max(image.extent.width, 1))
        if scale < 1 {
            image = image.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
        }
        let quad = documentQuad(image)
        guard let space = CGColorSpace(name: CGColorSpace.sRGB),
              let jpeg = context.jpegRepresentation(
                  of: image.settingProperties([:]), colorSpace: space,
                  options: [kCGImageDestinationLossyCompressionQuality as CIImageRepresentationOption: 0.6]) else { return }
        emit(["event": "frame", "jpeg": jpeg.base64EncodedString(), "width": Int(image.extent.width),
              "height": Int(image.extent.height), "quad": quad ?? NSNull()])
    }
}

let camera = Camera()
Thread {
    while let line = readLine(strippingNewline: true) {
        guard line.utf8.count <= 4096,
              let data = line.data(using: .utf8),
              let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let command = object["cmd"] as? String else {
            // Through the control queue, so replies keep the order commands arrived in.
            camera.control.async { fail("command", "Invalid camera command.") }
            continue
        }
        camera.control.async { camera.handle(command, object) }
    }
    // The app closed our input: release the camera and exit.
    camera.control.sync { camera.handle("quit", [:]) }
}.start()
emit(["event": "ready"])
dispatchMain()
