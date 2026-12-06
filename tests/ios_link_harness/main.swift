// Runs the iPhone app's protocol code (Wire.swift, CameraTypes.swift, CameraLink.swift) on the Mac
// with a stand-in camera, for tests/test_ios_camera_link.py (compiled as main.swift). No camera or phone is used.
//
//   ios_link_harness <port> <preview.jpg> <full.jpg> [deny|slow]
// stdout: "listening", "camera:start <width> <fps>", "camera:stop", "camera:on" / "camera:off" (after "status"),
//         "pages:<n>" (after "status": page images sent so far)
// stdin:  "interrupt <reason>", "resume", "status", "deactivate", "activate", "quit"
// "slow" makes start take 0.8 s, like a first start or the first-run camera prompt on the phone.

import Foundation

func say(_ line: String) {
    FileHandle.standardOutput.write(Data((line + "\n").utf8))
}

final class FakeCamera: CameraControlling {
    weak var delegate: CameraEngineDelegate?
    private let queue = DispatchQueue(label: "fake.camera")
    private let preview: Data
    private let full: Data
    private let deny: Bool
    private let slow: Bool
    private var timer: DispatchSourceTimer?
    private var pendingGrab: ((Result<EncodedImage, CameraFailure>) -> Void)?
    private let quad: [[Double]] = [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]

    init(preview: Data, full: Data, deny: Bool, slow: Bool) {
        self.preview = preview
        self.full = full
        self.deny = deny
        self.slow = slow
    }

    /// Reports whether the camera is on now, after everything queued before this call.
    func report() {
        queue.async { say(self.timer == nil ? "camera:off" : "camera:on") }
    }

    func start(previewWidth: Int, fps: Int, completion: @escaping (Result<CameraSizes, CameraFailure>) -> Void) {
        queue.async {
            if self.deny {
                completion(.failure(.permission))
                return
            }
            if self.slow {
                Thread.sleep(forTimeInterval: 0.8)   // the real camera blocks its queue while starting
            }
            say("camera:start \(previewWidth) \(fps)")
            self.timer?.cancel()
            let timer = DispatchSource.makeTimerSource(queue: self.queue)
            timer.schedule(deadline: .now(), repeating: 1.0 / Double(fps))
            timer.setEventHandler { [weak self = self] in
                guard let self else { return }
                self.delegate?.cameraPreview(EncodedImage(jpeg: self.preview, width: 48, height: 64, quad: self.quad))
            }
            timer.resume()
            self.timer = timer
            completion(.success(CameraSizes(videoWidth: 3024, videoHeight: 4032, photoWidth: 6048, photoHeight: 8064)))
        }
    }

    func stop(completion: (() -> Void)?) {
        queue.async {
            self.timer?.cancel()
            self.timer = nil
            if let grab = self.pendingGrab {
                self.pendingGrab = nil
                grab(.failure(.capture("The camera was stopped before the frame was read.")))
            }
            say("camera:stop")
            completion?()
        }
    }

    func grab(completion: @escaping (Result<EncodedImage, CameraFailure>) -> Void) {
        queue.async {
            guard self.timer != nil else {
                completion(.failure(.capture("Start the camera before reading a video frame.")))
                return
            }
            self.pendingGrab = completion
            self.queue.asyncAfter(deadline: .now() + 0.3) {
                guard let grab = self.pendingGrab else { return }
                self.pendingGrab = nil
                grab(.success(EncodedImage(jpeg: self.full, width: 300, height: 400, quad: nil)))
            }
        }
    }

    func capturePhoto(completion: @escaping (Result<EncodedImage, CameraFailure>) -> Void) {
        queue.asyncAfter(deadline: .now() + 0.1) {
            completion(.success(EncodedImage(jpeg: self.full, width: 300, height: 400, quad: self.quad)))
        }
    }
}

let arguments = CommandLine.arguments
guard arguments.count >= 4, let port = UInt16(arguments[1]),
      let preview = try? Data(contentsOf: URL(fileURLWithPath: arguments[2])),
      let full = try? Data(contentsOf: URL(fileURLWithPath: arguments[3])) else {
    FileHandle.standardError.write(Data("usage: ios_link_harness <port> <preview.jpg> <full.jpg> [deny]\n".utf8))
    exit(2)
}
let mode = arguments.count > 4 ? arguments[4] : ""
let camera = FakeCamera(preview: preview, full: full, deny: mode == "deny", slow: mode == "slow")
let link = CameraLink(camera: camera, port: port)
link.onListening = { say("listening") }
link.activate()

let input = Thread {
    while let line = readLine() {
        if line.hasPrefix("interrupt ") {
            camera.delegate?.cameraInterrupted(String(line.dropFirst("interrupt ".count)))
        } else if line == "resume" {
            camera.delegate?.cameraResumed()
        } else if line == "status" {
            camera.report()
            DispatchQueue.main.async { say("pages:\(link.pagesSent)") }
        } else if line == "deactivate" {
            link.deactivate()
        } else if line == "activate" {
            link.activate()
        } else if line == "quit" {
            break
        }
    }
    exit(0)
}
input.start()
dispatchMain()
