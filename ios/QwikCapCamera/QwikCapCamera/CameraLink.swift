// The protocol in docs/USB_CAMERA_PROTOCOL.md: one Mac at a time, hello first, camera on only
// between start and stop, everything off when the cable is unplugged or the app leaves the screen.

import Foundation
#if canImport(UIKit)
import UIKit
#endif

final class CameraLink: NSObject, ObservableObject, CameraEngineDelegate {
    enum State: Equatable {
        case waiting
        case connected
        case streaming
        case paused(String)
        case failed(String)
    }

    @Published private(set) var state: State = .waiting
    /// The page outline the phone found on the latest preview frame (TL, TR, BR, BL, normalized, origin
    /// top-left), the same one sent to the Mac. Nil when no page is found or the camera is off.
    @Published private(set) var outline: [[Double]]?
    /// Goes up by one each time a page image is sent to the Mac (for a brief "Page sent" flash).
    @Published private(set) var pagesSent = 0
    /// Called on the link's queue once the listener is up (tests use it to know when to connect).
    var onListening: (() -> Void)?

    let camera: CameraControlling
    private let listener: LoopbackListener
    private let control = DispatchQueue(label: "qwikcap.link")

    // Control queue only.
    private var connection: Connection?
    private var greeted = false
    private var running = false
    private var pending = false
    private var active = false          // between activate() and deactivate()
    private var outlineShown = false    // an outline is on screen (main thread holds the value)

    init(camera: CameraControlling, port: UInt16 = Wire.port) {
        self.camera = camera
        self.listener = LoopbackListener(port: port)
        super.init()
        camera.delegate = self
        listener.onAccept = { [weak self] fd in
            guard let self else {
                Wire.discard(fd)
                return
            }
            self.control.async { self.accept(fd) }
        }
    }

    // MARK: app lifecycle

    func activate() {
        control.async {
            self.active = true
            do {
                try self.listener.start()
                self.onListening?()
                if self.connection == nil { self.publish(.waiting) }
            } catch {
                self.publish(.failed("The USB link could not open. Close QwikCap Camera and open it again."))
            }
        }
    }

    func deactivate() {
        control.async {
            self.active = false
            if let connection = self.connection {
                if self.greeted {
                    connection.send(["event": "interrupted", "reason": "QwikCap Camera left the iPhone screen."])
                }
                connection.afterPendingSends { connection.close() }
            }
            self.connection = nil
            self.greeted = false
            self.running = false
            self.pending = false
            self.camera.stop(completion: nil)
            self.listener.stop()
            self.keepScreenOn(false)
            self.showOutline(nil)
        }
    }

    // MARK: connections

    private func accept(_ fd: Int32) {
        guard active else {
            // Accepted just before the app left the screen: refuse it.
            Wire.discard(fd)
            return
        }
        if let current = connection, !current.isClosed {
            let extra = Connection(fd: fd)
            extra.send(["event": "error", "code": "busy",
                        "message": "The iPhone is already connected to QwikCap on another session. Close that one first."])
            extra.afterPendingSends { extra.close() }
            return
        }
        if connection != nil {
            // The previous Mac closed but its close has not been handled yet: tidy up for it first.
            disconnected()
        }
        let link = Connection(fd: fd)
        connection = link
        greeted = false
        running = false
        pending = false
        link.onCommand = { [weak self, weak link] command in
            self?.control.async {
                guard let self, let link, link === self.connection else { return }
                self.handle(command, from: link)
            }
        }
        link.onClose = { [weak self, weak link] in
            self?.control.async {
                guard let self, let link, link === self.connection else { return }
                self.disconnected()
            }
        }
        link.start()
    }

    /// The current Mac is gone. Always stops the camera, even when it is still starting (or waiting
    /// for the first-run permission prompt), so it never runs with nobody connected. The camera's own
    /// queue runs this stop after any start queued before it.
    private func disconnected() {
        connection = nil
        greeted = false
        pending = false
        running = false
        camera.stop(completion: nil)
        keepScreenOn(false)
        showOutline(nil)
        publish(.waiting)
    }

    private func fail(_ link: Connection, _ code: String, _ message: String, close: Bool = false) {
        link.send(["event": "error", "code": code, "message": String(message.prefix(300))])
        if close {
            link.afterPendingSends { link.close() }
            // Stop listening to it now, so commands it pipelined after this one are ignored.
            if link === connection { disconnected() }
        }
    }

    // MARK: commands

    private func handle(_ command: [String: Any], from link: Connection) {
        let name = command["cmd"] as? String
        guard greeted || name == "hello" else {
            fail(link, "command", "Send hello first.", close: true)
            return
        }
        switch name {
        case "hello":
            guard (command["version"] as? Int) == 1 else {
                fail(link, "version", "This QwikCap Camera app speaks protocol version 1. Update QwikCap or the iPhone app.", close: true)
                return
            }
            greeted = true
            link.send(["event": "hello", "version": 1, "app": "QwikCap Camera", "appVersion": Self.appVersion, "model": Self.model])
            keepScreenOn(true)
            if !running { publish(.connected) }
        case "start":
            let width = min(max(command["previewWidth"] as? Int ?? 960, 160), 1600)
            let fps = min(max(command["fps"] as? Int ?? 5, 1), 10)
            camera.start(previewWidth: width, fps: fps) { [weak self] result in
                self?.control.async {
                    // A start for a Mac that is gone needs no stop here: whatever made it go (disconnect,
                    // fail, deactivate) already queued camera.stop after this start.
                    guard let self, link === self.connection else { return }
                    switch result {
                    case .success(let sizes):
                        self.running = true
                        link.send(["event": "started", "videoWidth": sizes.videoWidth, "videoHeight": sizes.videoHeight,
                                   "photoWidth": sizes.photoWidth, "photoHeight": sizes.photoHeight])
                        self.publish(.streaming)
                    case .failure(let failure):
                        self.fail(link, failure.code, failure.message)
                    }
                }
            }
        case "grab", "capture":
            guard running else {
                fail(link, "capture", "Start the camera first.")
                return
            }
            guard !pending else {
                fail(link, "capture", "A capture is already in progress.")
                return
            }
            pending = true
            let event = name == "grab" ? "grabbed" : "captured"
            let done: (Result<EncodedImage, CameraFailure>) -> Void = { [weak self] result in
                self?.control.async {
                    guard let self else { return }
                    self.pending = false
                    guard link === self.connection else { return }
                    switch result {
                    case .success(let image):
                        link.send(["event": event, "width": image.width, "height": image.height,
                                   "quad": image.quad.map { $0 as Any } ?? NSNull()], payload: image.jpeg)
                        DispatchQueue.main.async { self.pagesSent += 1 }
                    case .failure(let failure):
                        self.fail(link, "capture", failure.message)
                    }
                }
            }
            if name == "grab" {
                camera.grab(completion: done)
            } else {
                camera.capturePhoto(completion: done)
            }
        case "stop":
            camera.stop { [weak self] in
                self?.control.async {
                    guard let self, link === self.connection else { return }
                    self.running = false
                    link.send(["event": "stopped"])
                    self.showOutline(nil)
                    self.publish(.connected)
                }
            }
        case "ping":
            link.send(["event": "pong"])
        default:
            fail(link, "command", "Unknown command.")
        }
    }

    // MARK: camera events (camera queues)

    func cameraPreview(_ image: EncodedImage) {
        control.async {
            guard self.running, let link = self.connection else { return }
            link.send(["event": "frame", "width": image.width, "height": image.height,
                       "quad": image.quad.map { $0 as Any } ?? NSNull()], payload: image.jpeg, droppable: true)
            self.showOutline(image.quad)
        }
    }

    // Interruptions only matter to a greeted Mac whose camera is running.
    func cameraInterrupted(_ reason: String) {
        control.async {
            guard self.greeted, self.running, let link = self.connection else { return }
            link.send(["event": "interrupted", "reason": reason])
            self.showOutline(nil)
            self.publish(.paused(reason))
        }
    }

    func cameraResumed() {
        control.async {
            guard self.greeted, self.running, let link = self.connection else { return }
            link.send(["event": "resumed"])
            self.publish(.streaming)
        }
    }

    // MARK: helpers

    private func publish(_ value: State) {
        DispatchQueue.main.async { self.state = value }
    }

    /// Control queue. Sent to the screen at most once per preview frame, and only when it changes.
    private func showOutline(_ quad: [[Double]]?) {
        guard quad != nil || outlineShown else { return }
        outlineShown = quad != nil
        DispatchQueue.main.async { self.outline = quad }
    }

    private func keepScreenOn(_ on: Bool) {
        #if canImport(UIKit)
        DispatchQueue.main.async { UIApplication.shared.isIdleTimerDisabled = on }
        #endif
    }

    static let appVersion = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "1.0"

    /// Hardware model identifier such as "iPhone17,5"; never the phone's own name.
    static let model: String = {
        var info = utsname()
        uname(&info)
        return withUnsafeBytes(of: &info.machine) { raw in
            String(decoding: raw.prefix { $0 != 0 }, as: UTF8.self)
        }
    }()
}
