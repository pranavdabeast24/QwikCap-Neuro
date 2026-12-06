// QwikCap Camera: turns this iPhone into a wired document camera for QwikCap on a Mac.
// It talks to the Mac only through the USB cable and saves nothing on the phone.
//
// Privacy on screen: the camera view is covered whenever the app is not the active app (so the
// app-switcher snapshot is blank), and hidden while the screen is recorded, mirrored or shared.
// iOS cannot block screenshots; nothing here keeps or shares them.

import AVFoundation
import SwiftUI
import UIKit

@main
struct QwikCapCameraApp: App {
    private let engine: CameraEngine
    @StateObject private var link: CameraLink
    @Environment(\.scenePhase) private var phase

    init() {
        let engine = CameraEngine()
        self.engine = engine
        _link = StateObject(wrappedValue: CameraLink(camera: engine))
    }

    var body: some Scene {
        WindowGroup {
            ContentView(link: link, session: engine.session, phase: phase)
                .onAppear { link.activate() }
                .onChange(of: phase) { _, newPhase in
                    switch newPhase {
                    case .active: link.activate()
                    case .background: link.deactivate()
                    default: break
                    }
                }
        }
    }
}

struct ContentView: View {
    @ObservedObject var link: CameraLink
    let session: AVCaptureSession
    let phase: ScenePhase
    @State private var screenShared = false
    @State private var flash = false

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            VStack(spacing: 12) {
                viewfinder
                statusCard
            }
            .padding(.horizontal)
            if phase != .active {
                PrivacyCover()
            }
        }
        .background(ScreenCaptureWatcher(isShared: $screenShared).frame(width: 0, height: 0))
        .preferredColorScheme(.dark)
        .onChange(of: link.pagesSent) { _, _ in
            UIImpactFeedbackGenerator(style: .light).impactOccurred()
            withAnimation(.easeOut(duration: 0.1)) { flash = true }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.7) {
                withAnimation(.easeIn(duration: 0.3)) { flash = false }
            }
        }
    }

    /// The camera view, exactly 3:4 portrait like the frames sent to the Mac, with the page outline.
    private var viewfinder: some View {
        ZStack {
            Color(white: 0.08)
            if showPreview && !screenShared {
                CameraPreview(session: session)
                PageOutline(quad: link.outline)
            } else if showPreview {
                Text("Camera view hidden while the screen is recorded or shared. QwikCap on the Mac still sees the page.")
                    .multilineTextAlignment(.center)
                    .padding()
            } else {
                Image(systemName: "doc.viewfinder")
                    .font(.system(size: 56))
                    .foregroundStyle(.secondary)
            }
            if flash {
                Text("Page sent to the Mac")
                    .font(.headline)
                    .padding(.horizontal, 16)
                    .padding(.vertical, 10)
                    .background(.green.opacity(0.85), in: Capsule())
                    .transition(.opacity)
            }
        }
        .aspectRatio(3.0 / 4.0, contentMode: .fit)
        .clipShape(RoundedRectangle(cornerRadius: 12))
    }

    private var statusCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(statusText).font(.body).fixedSize(horizontal: false, vertical: true)
            Label("USB cable only. Nothing is saved on this iPhone.", systemImage: "cable.connector")
                .font(.footnote)
                .foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding()
        .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 14))
    }

    private var showPreview: Bool {
        switch link.state {
        case .streaming, .paused: return true
        default: return false
        }
    }

    private var statusText: String {
        switch link.state {
        case .waiting:
            return "Waiting for QwikCap on the Mac. Connect this iPhone with the USB cable, then choose Capture from camera on the Mac."
        case .connected:
            return "Connected to QwikCap over USB. The camera is off."
        case .streaming:
            return link.outline == nil ? "Place a page under the camera." : "Page found. Hold still."
        case .paused(let reason):
            return "Camera paused: \(reason)"
        case .failed(let message):
            return message
        }
    }
}

/// Covers everything while the app is not the active app, so the app switcher never shows the camera.
struct PrivacyCover: View {
    var body: some View {
        ZStack {
            Color.black
            Text("QwikCap Camera").font(.title2.weight(.semibold)).foregroundStyle(.white)
        }
        .ignoresSafeArea()
    }
}

/// The page outline the phone found (the same one sent to the Mac), drawn over the camera view.
struct PageOutline: View {
    let quad: [[Double]]?

    var body: some View {
        GeometryReader { geometry in
            if let points = points(in: geometry.size) {
                Path { path in
                    path.addLines(points)
                    path.closeSubpath()
                }
                .stroke(Color.green, style: StrokeStyle(lineWidth: 3, lineJoin: .round))
            }
        }
        .allowsHitTesting(false)
    }

    private func points(in size: CGSize) -> [CGPoint]? {
        guard let quad, quad.count == 4, quad.allSatisfy({ $0.count == 2 }) else { return nil }
        return quad.map { CGPoint(x: $0[0] * size.width, y: $0[1] * size.height) }
    }
}

/// The live camera view, upright and letterboxed to 3:4 so normalized page outlines map straight onto it.
struct CameraPreview: UIViewRepresentable {
    let session: AVCaptureSession

    func makeUIView(context: Context) -> PreviewView {
        let view = PreviewView()
        view.previewLayer.session = session
        view.previewLayer.videoGravity = .resizeAspect
        view.makeUpright()
        return view
    }

    func updateUIView(_ uiView: PreviewView, context: Context) {
        uiView.makeUpright()
    }
}

final class PreviewView: UIView {
    override class var layerClass: AnyClass { AVCaptureVideoPreviewLayer.self }
    var previewLayer: AVCaptureVideoPreviewLayer { layer as! AVCaptureVideoPreviewLayer }

    func makeUpright() {
        if let connection = previewLayer.connection, connection.isVideoRotationAngleSupported(90),
           connection.videoRotationAngle != 90 {
            connection.videoRotationAngle = 90
        }
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        makeUpright()
    }
}

/// Reports whether the screen is being recorded, mirrored, AirPlayed or captured over the cable.
struct ScreenCaptureWatcher: UIViewRepresentable {
    @Binding var isShared: Bool

    func makeUIView(context: Context) -> CaptureStateView {
        let view = CaptureStateView()
        view.onChange = { shared in
            DispatchQueue.main.async {
                if isShared != shared { isShared = shared }
            }
        }
        return view
    }

    func updateUIView(_ uiView: CaptureStateView, context: Context) {}
}

final class CaptureStateView: UIView {
    var onChange: ((Bool) -> Void)?

    override init(frame: CGRect) {
        super.init(frame: frame)
        isUserInteractionEnabled = false
        registerForTraitChanges([UITraitSceneCaptureState.self]) { (view: CaptureStateView, _: UITraitCollection) in
            view.report()
        }
    }

    required init?(coder: NSCoder) {
        fatalError("not used")
    }

    override func didMoveToWindow() {
        super.didMoveToWindow()
        report()
    }

    fileprivate func report() {
        onChange?(traitCollection.sceneCaptureState == .active)
    }
}
