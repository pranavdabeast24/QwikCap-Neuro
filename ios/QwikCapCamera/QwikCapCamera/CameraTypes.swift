// Camera types shared by the protocol and the camera. No AVFoundation here, so the protocol code
// also builds on a Mac for tests (tests/test_ios_camera_link.py) with a stand-in camera.

import Foundation

struct EncodedImage {
    let jpeg: Data
    let width: Int
    let height: Int
    let quad: [[Double]]?
}

enum CameraFailure: Error {
    case permission
    case camera(String)
    case capture(String)

    var code: String {
        switch self {
        case .permission: return "permission"
        case .camera: return "camera"
        case .capture: return "capture"
        }
    }

    var message: String {
        switch self {
        case .permission:
            return "Camera access is off for QwikCap Camera on the iPhone. Turn it on in Settings › Privacy & Security › Camera."
        case .camera(let text), .capture(let text):
            return text
        }
    }
}

struct CameraSizes {
    let videoWidth: Int
    let videoHeight: Int
    let photoWidth: Int
    let photoHeight: Int
}

protocol CameraEngineDelegate: AnyObject {
    func cameraPreview(_ image: EncodedImage)
    func cameraInterrupted(_ reason: String)
    func cameraResumed()
}

/// What the protocol needs from a camera. CameraEngine is the real one.
protocol CameraControlling: AnyObject {
    var delegate: CameraEngineDelegate? { get set }
    func start(previewWidth: Int, fps: Int, completion: @escaping (Result<CameraSizes, CameraFailure>) -> Void)
    func stop(completion: (() -> Void)?)
    func grab(completion: @escaping (Result<EncodedImage, CameraFailure>) -> Void)
    func capturePhoto(completion: @escaping (Result<EncodedImage, CameraFailure>) -> Void)
}
