// The back camera: live video, preview frames with the page outline, full-resolution frames and
// in-memory still photos. Nothing is written to storage or the photo library; every image is
// re-encoded as a portrait JPEG without metadata before it leaves this class.

import AVFoundation
import CoreImage
import QuartzCore
import Vision

/// Page outline: TL, TR, BR, BL, normalized, origin top-left (same as the Mac helper).
func documentQuad(_ image: CIImage) -> [[Double]]? {
    let request = VNDetectDocumentSegmentationRequest()
    let handler = VNImageRequestHandler(ciImage: image, options: [:])
    guard (try? handler.perform([request])) != nil,
          let page = request.results?.first, page.confidence >= 0.5 else { return nil }
    return [page.topLeft, page.topRight, page.bottomRight, page.bottomLeft].map {
        [Double($0.x), Double(1 - $0.y)]
    }
}

final class CameraEngine: NSObject, CameraControlling, AVCaptureVideoDataOutputSampleBufferDelegate, AVCapturePhotoCaptureDelegate {
    let session = AVCaptureSession()
    weak var delegate: CameraEngineDelegate?

    private let sessionQueue = DispatchQueue(label: "qwikcap.camera.session")
    private let frames = DispatchQueue(label: "qwikcap.camera.frames")
    private let context = CIContext(options: [.cacheIntermediates: false])
    private let colorSpace = CGColorSpace(name: CGColorSpace.sRGB)!
    private let videoOutput = AVCaptureVideoDataOutput()
    private let photoOutput = AVCapturePhotoOutput()

    // Session queue only.
    private var configured = false
    /// Bumped by every start and stop. A start that finishes after a later stop (for example once the
    /// first-run camera prompt is answered) sees a newer generation and leaves the camera off.
    private var generation = 0
    private var sizes = CameraSizes(videoWidth: 0, videoHeight: 0, photoWidth: 0, photoHeight: 0)
    private var photoHandler: ((Result<EncodedImage, CameraFailure>) -> Void)?
    private var photoID: Int64?

    // Frames queue only.
    private var streaming = false
    private var previewWidth = 960
    private var previewInterval: CFTimeInterval = 0.2
    private var lastPreview: CFTimeInterval = 0
    private var grabHandler: ((Result<EncodedImage, CameraFailure>) -> Void)?
    private var grabToken = 0

    override init() {
        super.init()
        let center = NotificationCenter.default
        center.addObserver(self, selector: #selector(interrupted(_:)), name: AVCaptureSession.wasInterruptedNotification, object: session)
        center.addObserver(self, selector: #selector(interruptionEnded(_:)), name: AVCaptureSession.interruptionEndedNotification, object: session)
        center.addObserver(self, selector: #selector(runtimeError(_:)), name: AVCaptureSession.runtimeErrorNotification, object: session)
    }

    // MARK: start and stop

    func start(previewWidth: Int, fps: Int, completion: @escaping (Result<CameraSizes, CameraFailure>) -> Void) {
        sessionQueue.async {
            self.generation += 1
            let ticket = self.generation
            switch AVCaptureDevice.authorizationStatus(for: .video) {
            case .authorized:
                self.startAuthorized(previewWidth: previewWidth, fps: fps, completion: completion)
            case .notDetermined:
                AVCaptureDevice.requestAccess(for: .video) { granted in
                    self.sessionQueue.async {
                        guard ticket == self.generation else {
                            // Stopped (or restarted) while the prompt was open: never turn the camera on for it.
                            completion(.failure(.camera("The camera was stopped before it started.")))
                            return
                        }
                        if granted {
                            self.startAuthorized(previewWidth: previewWidth, fps: fps, completion: completion)
                        } else {
                            completion(.failure(.permission))
                        }
                    }
                }
            default:
                completion(.failure(.permission))
            }
        }
    }

    func stop(completion: (() -> Void)? = nil) {
        sessionQueue.async {
            self.generation += 1
            self.frames.sync {
                self.streaming = false
                self.failGrab(.capture("The camera was stopped before the frame was read."))
            }
            if self.session.isRunning {
                self.session.stopRunning()
            }
            self.photoID = nil
            if let handler = self.photoHandler {
                self.photoHandler = nil
                handler(.failure(.capture("The camera was stopped before the photo was taken.")))
            }
            completion?()
        }
    }

    private func startAuthorized(previewWidth: Int, fps: Int, completion: @escaping (Result<CameraSizes, CameraFailure>) -> Void) {
        if !configured {
            if let failure = configure() {
                completion(.failure(failure))
                return
            }
            configured = true
        }
        frames.sync {
            self.previewWidth = previewWidth
            self.previewInterval = 1.0 / Double(fps)
            self.streaming = true
        }
        if !session.isRunning {
            session.startRunning()
        }
        guard session.isRunning || session.isInterrupted else {
            frames.sync { self.streaming = false }
            completion(.failure(.camera("The iPhone camera could not start. Close other camera apps and try again.")))
            return
        }
        completion(.success(sizes))
    }

    private func configure() -> CameraFailure? {
        guard let device = AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: .back),
              let input = try? AVCaptureDeviceInput(device: device) else {
            return .camera("This iPhone's back camera is not available.")
        }
        session.beginConfiguration()
        var failure: CameraFailure?
        if !session.canAddInput(input) {
            failure = .camera("The iPhone camera is busy. Close other camera apps and try again.")
        } else {
            session.addInput(input)
            videoOutput.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
            videoOutput.alwaysDiscardsLateVideoFrames = true
            videoOutput.setSampleBufferDelegate(self, queue: frames)
            if session.canAddOutput(videoOutput), session.canAddOutput(photoOutput) {
                session.addOutput(videoOutput)
                session.addOutput(photoOutput)
                failure = chooseFormat(device)
            } else {
                failure = .camera("The iPhone camera could not be set up.")
            }
        }
        if failure != nil {
            for input in session.inputs { session.removeInput(input) }
            for output in session.outputs { session.removeOutput(output) }
        }
        // Commit before reading the active format: a preset only takes effect on commit.
        session.commitConfiguration()
        if let failure { return failure }

        if (try? device.lockForConfiguration()) != nil {
            if device.isFocusModeSupported(.continuousAutoFocus) { device.focusMode = .continuousAutoFocus }
            if device.isAutoFocusRangeRestrictionSupported { device.autoFocusRangeRestriction = .near }
            if device.isSmoothAutoFocusSupported { device.isSmoothAutoFocusEnabled = false }
            if device.isExposureModeSupported(.continuousAutoExposure) { device.exposureMode = .continuousAutoExposure }
            device.unlockForConfiguration()
        }

        let format = device.activeFormat
        let largest = format.supportedMaxPhotoDimensions.max { $0.width * $0.height < $1.width * $1.height }
        if let largest { photoOutput.maxPhotoDimensions = largest }
        photoOutput.maxPhotoQualityPrioritization = .quality
        if let connection = photoOutput.connection(with: .video), connection.isVideoRotationAngleSupported(90) {
            connection.videoRotationAngle = 90
        }

        let video = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
        let photo = photoOutput.maxPhotoDimensions
        // Report portrait sizes: width is the short side.
        sizes = CameraSizes(videoWidth: Int(min(video.width, video.height)), videoHeight: Int(max(video.width, video.height)),
                            photoWidth: Int(min(photo.width, photo.height)), photoHeight: Int(max(photo.width, photo.height)))
        return nil
    }

    /// Inside beginConfiguration: the best format, or a preset when none fits.
    private func chooseFormat(_ device: AVCaptureDevice) -> CameraFailure? {
        guard let format = Self.bestFormat(device) else {
            session.sessionPreset = session.canSetSessionPreset(.hd4K3840x2160) ? .hd4K3840x2160 : .high
            return nil
        }
        do {
            try device.lockForConfiguration()
            device.activeFormat = format
            device.activeVideoMinFrameDuration = CMTime(value: 1, timescale: 15)
            device.unlockForConfiguration()
            return nil
        } catch {
            return .camera("The iPhone camera could not be set up.")
        }
    }

    /// The largest 4:3 format up to 4032×3024 that runs at 15 fps and works with both outputs in sRGB or P3.
    /// Among equal video sizes: larger still photos, then unbinned, then full range.
    static func bestFormat(_ device: AVCaptureDevice) -> AVCaptureDevice.Format? {
        let needed = [ObjectIdentifier(AVCapturePhotoOutput.self), ObjectIdentifier(AVCaptureVideoDataOutput.self)]
        func score(_ format: AVCaptureDevice.Format) -> (Int, Int, Int, Int)? {
            let dims = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
            let width = Int(dims.width), height = Int(dims.height)
            let unsupported = Set(format.unsupportedCaptureOutputClasses.map { ObjectIdentifier($0) })
            guard width <= 4032, height <= 3024, width * 3 == height * 4,
                  !needed.contains(where: unsupported.contains),
                  format.supportedColorSpaces.contains(where: { $0 == .sRGB || $0 == .P3_D65 }),
                  format.videoSupportedFrameRateRanges.contains(where: { $0.minFrameRate <= 15 && $0.maxFrameRate >= 15 }) else { return nil }
            let photo = format.supportedMaxPhotoDimensions.map { Int($0.width) * Int($0.height) }.max() ?? 0
            let fullRange = CMFormatDescriptionGetMediaSubType(format.formatDescription) == kCVPixelFormatType_420YpCbCr8BiPlanarFullRange
            return (width * height, photo, format.isVideoBinned ? 0 : 1, fullRange ? 1 : 0)
        }
        return device.formats.compactMap { format in score(format).map { (format, $0) } }
            .max { $0.1 < $1.1 }?.0
    }

    // MARK: frames

    func grab(completion: @escaping (Result<EncodedImage, CameraFailure>) -> Void) {
        frames.async {
            guard self.streaming else {
                completion(.failure(.capture("Start the camera before reading a video frame.")))
                return
            }
            guard self.grabHandler == nil else {
                completion(.failure(.capture("A capture is already in progress.")))
                return
            }
            self.grabToken += 1
            let token = self.grabToken
            self.grabHandler = completion
            self.frames.asyncAfter(deadline: .now() + 5) {
                if self.grabToken == token {
                    self.failGrab(.capture("No video frame arrived. Check the iPhone camera and try again."))
                }
            }
        }
    }

    private func failGrab(_ failure: CameraFailure) {
        guard let handler = grabHandler else { return }
        grabHandler = nil
        grabToken += 1
        handler(.failure(failure))
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        guard streaming, let buffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        // Buffers arrive in the sensor's landscape orientation; turn them upright for a portrait phone.
        let image = upright(CIImage(cvPixelBuffer: buffer).oriented(.right))
        if let handler = grabHandler {
            grabHandler = nil
            grabToken += 1
            if let encoded = encode(image, quality: 0.92, quadFrom: scaled(image, toWidth: 1024)) {
                handler(.success(encoded))
            } else {
                handler(.failure(.capture("The video frame could not be read. Try again.")))
            }
            lastPreview = 0
            return
        }
        let now = CACurrentMediaTime()
        guard now - lastPreview >= previewInterval, let delegate else { return }
        lastPreview = now
        let small = scaled(image, toWidth: previewWidth)
        if let preview = encode(small, quality: 0.6, quadFrom: small) {
            delegate.cameraPreview(preview)
        }
    }

    // MARK: still photos (in memory only)

    func capturePhoto(completion: @escaping (Result<EncodedImage, CameraFailure>) -> Void) {
        sessionQueue.async {
            guard self.session.isRunning else {
                completion(.failure(.capture("Start the camera before taking a photo.")))
                return
            }
            guard self.photoHandler == nil else {
                completion(.failure(.capture("A capture is already in progress.")))
                return
            }
            let settings: AVCapturePhotoSettings
            if self.photoOutput.availablePhotoCodecTypes.contains(.jpeg) {
                settings = AVCapturePhotoSettings(format: [AVVideoCodecKey: AVVideoCodecType.jpeg])
            } else {
                settings = AVCapturePhotoSettings()
            }
            settings.maxPhotoDimensions = self.photoOutput.maxPhotoDimensions
            settings.photoQualityPrioritization = .quality
            self.photoHandler = completion
            self.photoID = settings.uniqueID
            self.photoOutput.capturePhoto(with: settings, delegate: self)
        }
    }

    func photoOutput(_ output: AVCapturePhotoOutput, didFinishProcessingPhoto photo: AVCapturePhoto, error: Error?) {
        let id = photo.resolvedSettings.uniqueID
        var result: Result<EncodedImage, CameraFailure> = .failure(.capture("The photo could not be taken. Try again."))
        if error == nil, let data = photo.fileDataRepresentation(),
           var image = CIImage(data: data, options: [.applyOrientationProperty: true]) {
            image = upright(image)
            if image.extent.width > image.extent.height {
                image = upright(image.oriented(.right))
            }
            if let encoded = encode(image, quality: 0.92, quadFrom: scaled(image, toWidth: 1024)) {
                result = .success(encoded)
            }
        }
        sessionQueue.async {
            guard id == self.photoID, let handler = self.photoHandler else { return }
            self.photoID = nil
            self.photoHandler = nil
            handler(result)
        }
    }

    // MARK: encoding

    private func upright(_ image: CIImage) -> CIImage {
        image.transformed(by: CGAffineTransform(translationX: -image.extent.origin.x, y: -image.extent.origin.y))
    }

    private func scaled(_ image: CIImage, toWidth width: Int) -> CIImage {
        let factor = min(1, CGFloat(width) / image.extent.width)
        return factor < 1 ? upright(image.transformed(by: CGAffineTransform(scaleX: factor, y: factor))) : image
    }

    /// JPEG without metadata (no EXIF, no location), plus the page outline found on `quadFrom`.
    private func encode(_ image: CIImage, quality: Double, quadFrom source: CIImage) -> EncodedImage? {
        let options = [kCGImageDestinationLossyCompressionQuality as CIImageRepresentationOption: quality]
        // Drop the camera's properties (capture time, device, lens, maker notes) so only format tags remain.
        let bare = image.settingProperties([:])
        guard let jpeg = context.jpegRepresentation(of: bare, colorSpace: colorSpace, options: options) else { return nil }
        return EncodedImage(jpeg: jpeg, width: Int(image.extent.width.rounded()), height: Int(image.extent.height.rounded()),
                            quad: documentQuad(source))
    }

    // MARK: interruptions

    @objc private func interrupted(_ note: Notification) {
        var reason = "The camera paused."
        if let raw = note.userInfo?[AVCaptureSessionInterruptionReasonKey] as? Int,
           let value = AVCaptureSession.InterruptionReason(rawValue: raw) {
            switch value {
            case .videoDeviceNotAvailableInBackground:
                reason = "QwikCap Camera left the screen. Open it again on the iPhone."
            case .videoDeviceInUseByAnotherClient:
                reason = "Another app is using the iPhone camera."
            case .videoDeviceNotAvailableWithMultipleForegroundApps:
                reason = "The iPhone camera is unavailable while another app is on screen."
            case .videoDeviceNotAvailableDueToSystemPressure:
                reason = "The iPhone is too hot. Let it cool down."
            default:
                break
            }
        }
        delegate?.cameraInterrupted(reason)
    }

    @objc private func interruptionEnded(_ note: Notification) {
        delegate?.cameraResumed()
    }

    @objc private func runtimeError(_ note: Notification) {
        sessionQueue.async {
            // Only act while the camera is wanted; a stopped camera has nothing to restart.
            let wanted = self.frames.sync { self.streaming }
            guard wanted, !self.session.isRunning else { return }
            self.session.startRunning()
            if !self.session.isRunning {
                // Reported only when the restart failed, so every "interrupted" here is a real, lasting pause.
                self.delegate?.cameraInterrupted("The iPhone camera stopped unexpectedly. Stop and start the camera in QwikCap.")
            }
        }
    }
}
