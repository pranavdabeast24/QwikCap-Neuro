// The wire layer of docs/USB_CAMERA_PROTOCOL.md: a loopback-only listener and message framing.
//
// The listener binds 127.0.0.1 only. The Mac reaches it through usbmuxd over the USB cable;
// nothing on Wi-Fi or any other network can connect to it.

import Darwin
import Foundation

enum Wire {
    static let port: UInt16 = 61733
    static let maxHeader = 65_536
    static let maxPayload = 41_943_040

    /// Close a connection's descriptor that was never handed to a Connection.
    static func discard(_ fd: Int32) {
        Darwin.close(fd)
    }
}

/// One connected Mac. Reads commands on its own thread; writes on a serial queue.
final class Connection {
    private let fd: Int32
    private let sendQueue = DispatchQueue(label: "qwikcap.wire.send")
    private let stateLock = NSLock()
    private var closed = false
    private var readerActive = false
    private var fdCloseScheduled = false
    private var sending = 0

    var onCommand: (([String: Any]) -> Void)?
    var onClose: (() -> Void)?

    init(fd: Int32) {
        self.fd = fd
        var on: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, socklen_t(MemoryLayout<Int32>.size))
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &on, socklen_t(MemoryLayout<Int32>.size))
    }

    deinit {
        if !fdCloseScheduled {
            Darwin.close(fd)
        }
    }

    func start() {
        stateLock.lock()
        if closed || readerActive {
            stateLock.unlock()
            return
        }
        readerActive = true
        stateLock.unlock()
        // The reader keeps this connection alive until it exits, then schedules closing the descriptor.
        let thread = Thread { self.readLoop() }
        thread.name = "qwikcap.wire.read"
        thread.start()
    }

    var isClosed: Bool {
        stateLock.lock(); defer { stateLock.unlock() }
        return closed
    }

    /// Queue a message. With `droppable`, the message is skipped while another one is still being sent
    /// (used for preview frames, so they never pile up behind a slow cable).
    func send(_ header: [String: Any], payload: Data? = nil, droppable: Bool = false) {
        stateLock.lock()
        if closed || (droppable && sending > 0) {
            stateLock.unlock()
            return
        }
        sending += 1
        stateLock.unlock()
        sendQueue.async {
            defer {
                self.stateLock.lock(); self.sending -= 1; self.stateLock.unlock()
            }
            // Re-check closed on sendQueue right before writing so a send queued concurrently with
            // close() can never touch a closed or reused descriptor.
            guard !self.isClosed else { return }
            var header = header
            if let payload { header["size"] = payload.count }
            guard let json = try? JSONSerialization.data(withJSONObject: header),
                  json.count <= Wire.maxHeader, (payload?.count ?? 0) <= Wire.maxPayload else { return }
            var length = UInt32(json.count).bigEndian
            var message = Data(bytes: &length, count: 4)
            message.append(json)
            guard !self.isClosed else { return }
            guard self.writeAll(message), payload.map(self.writeAll) ?? true else {
                self.close()
                return
            }
        }
    }

    /// Run after every message queued so far has been written (or dropped).
    func afterPendingSends(_ work: @escaping () -> Void) {
        sendQueue.async(execute: work)
    }

    func close() {
        stateLock.lock()
        if closed {
            stateLock.unlock()
            return
        }
        closed = true
        // shutdown() is non-blocking and wakes the reader and any blocked write. Calling it while
        // holding stateLock guarantees the reader cannot exit and schedule Darwin.close(fd) first.
        _ = Darwin.shutdown(fd, SHUT_RDWR)
        let shouldCloseFD = !readerActive && !fdCloseScheduled
        if shouldCloseFD { fdCloseScheduled = true }
        stateLock.unlock()
        // Close the descriptor exactly once, only after the reader has exited and pending sends drain.
        if shouldCloseFD {
            sendQueue.async { [fd] in Darwin.close(fd) }
        }
        onClose?()
    }

    private func writeAll(_ data: Data) -> Bool {
        data.withUnsafeBytes { raw -> Bool in
            guard var pointer = raw.baseAddress else { return true }
            var remaining = raw.count
            while remaining > 0 {
                let written = Darwin.write(fd, pointer, remaining)
                if written < 0 && errno == EINTR { continue }
                if written <= 0 { return false }
                pointer += written
                remaining -= written
            }
            return true
        }
    }

    private func readExactly(_ count: Int) -> Data? {
        var data = Data(count: count)
        var offset = 0
        while offset < count {
            let got = data.withUnsafeMutableBytes { raw in
                Darwin.read(fd, raw.baseAddress! + offset, count - offset)
            }
            if got < 0 && errno == EINTR { continue }
            if got <= 0 { return nil }
            offset += got
        }
        return data
    }

    private func readLoop() {
        defer {
            var shouldCloseFD = false
            var notifyClose = false
            stateLock.lock()
            readerActive = false
            if !closed {
                closed = true
                _ = Darwin.shutdown(fd, SHUT_RDWR)
                notifyClose = true
            }
            if !fdCloseScheduled {
                fdCloseScheduled = true
                shouldCloseFD = true
            }
            stateLock.unlock()
            if shouldCloseFD {
                sendQueue.async { [fd] in Darwin.close(fd) }
            }
            if notifyClose {
                onClose?()
            }
        }
        while !isClosed {
            guard let prefix = readExactly(4) else { return }
            let length = Int(prefix.withUnsafeBytes { $0.loadUnaligned(as: UInt32.self).bigEndian })
            guard length >= 1, length <= Wire.maxHeader, let body = readExactly(length),
                  let header = (try? JSONSerialization.jsonObject(with: body)) as? [String: Any] else { return }
            if let size = header["size"] {
                // Commands carry no payload; read and discard one if a client sends it anyway.
                guard let size = size as? Int, size >= 0, size <= Wire.maxPayload else { return }
                var left = size
                while left > 0 {
                    let chunk = min(left, 1 << 20)
                    guard readExactly(chunk) != nil else { return }
                    left -= chunk
                }
            }
            onCommand?(header)
        }
    }
}

/// Accepts connections on 127.0.0.1 only (port 61733 unless a test picks another).
final class LoopbackListener {
    private let port: UInt16
    private let lock = NSLock()
    private var fd: Int32 = -1

    var onAccept: ((Int32) -> Void)?

    init(port: UInt16 = Wire.port) {
        self.port = port
    }

    deinit {
        stop()
    }

    var isListening: Bool {
        lock.lock(); defer { lock.unlock() }
        return fd >= 0
    }

    func start() throws {
        lock.lock(); defer { lock.unlock() }
        guard fd < 0 else { return }
        let socketFD = socket(AF_INET, SOCK_STREAM, 0)
        guard socketFD >= 0 else { throw POSIXError(.EIO) }
        var on: Int32 = 1
        setsockopt(socketFD, SOL_SOCKET, SO_REUSEADDR, &on, socklen_t(MemoryLayout<Int32>.size))
        var address = sockaddr_in()
        address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        address.sin_family = sa_family_t(AF_INET)
        address.sin_port = port.bigEndian
        address.sin_addr.s_addr = inet_addr("127.0.0.1")   // loopback only, never INADDR_ANY
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(socketFD, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard bound == 0, listen(socketFD, 2) == 0 else {
            let code = POSIXErrorCode(rawValue: errno) ?? .EIO
            Darwin.close(socketFD)
            throw POSIXError(code)
        }
        fd = socketFD
        let thread = Thread { [weak self] in self?.acceptLoop(socketFD) }
        thread.name = "qwikcap.wire.accept"
        thread.start()
    }

    func stop() {
        lock.lock()
        let socketFD = fd
        fd = -1
        lock.unlock()
        if socketFD >= 0 {
            shutdown(socketFD, SHUT_RDWR)
            Darwin.close(socketFD)
        }
    }

    private func acceptLoop(_ socketFD: Int32) {
        while true {
            let client = accept(socketFD, nil, nil)
            if client < 0 {
                if errno == EINTR { continue }
                return   // listener closed
            }
            if let onAccept {
                onAccept(client)
            } else {
                Darwin.close(client)
            }
        }
    }
}
