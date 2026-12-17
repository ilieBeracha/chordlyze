@preconcurrency import AVFoundation
import Foundation

/// A single serial writer for captured audio. Audio-engine ownership stays in
/// TakeRecorder; this component can also be exercised without a microphone.
final class TakeRecordingWriter: @unchecked Sendable {
    typealias Listener = @Sendable (UnsafeBufferPointer<Float>, Int64, Double) -> Void
    private let format: AVAudioFormat
    private let limit: Int64
    private let listener: Listener?
    private let write: (AVAudioPCMBuffer) throws -> Void
    private let queue = DispatchQueue(label: "chordlyze.take-writer", qos: .userInitiated)
    private let lock = NSLock()
    private var accepted: Int64 = 0
    private var reason: RecordingStopReason?
    private var failedWrite = false
    private var closed = false

    init(format: AVAudioFormat, limit: Int64, listener: Listener? = nil,
         write: @escaping (AVAudioPCMBuffer) throws -> Void) {
        self.format = format
        self.limit = limit
        self.listener = listener
        self.write = write
    }

    var stopReason: RecordingStopReason? { lock.lock(); defer { lock.unlock() }; return reason }
    var finished: Bool { stopReason != nil }

    func append(_ buffer: AVAudioPCMBuffer) {
        lock.lock()
        defer { lock.unlock() }
        guard reason == nil, let source = buffer.floatChannelData?[0] else { return }
        let frames = min(Int(buffer.frameLength), Int(limit - accepted))
        guard frames > 0 else { reason = .completed; return }
        guard let copy = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames)) else {
            reason = .writeFailed("There was not enough memory to capture audio."); return
        }
        copy.frameLength = AVAudioFrameCount(frames)
        copy.floatChannelData![0].update(from: source, count: frames)
        let position = accepted
        accepted += Int64(frames)
        if accepted >= limit { reason = .completed }
        let handoff = BufferHandoff(buffer: copy)
        // Enqueue while holding the lock: close cannot overtake an accepted buffer.
        queue.async { [self] in
            lock.lock(); let open = !closed && !failedWrite; lock.unlock()
            guard open else { return }
            do { try write(handoff.buffer) }
            catch {
                lock.lock()
                failedWrite = true
                reason = .writeFailed(error.localizedDescription)
                lock.unlock()
                return
            }
            listener?(UnsafeBufferPointer(start: handoff.buffer.floatChannelData![0], count: frames), position, format.sampleRate)
        }
    }

    func finish(reason incoming: RecordingStopReason) {
        lock.lock(); defer { lock.unlock() }
        // A failure outranks a scheduled end/user stop. Cleanup must never erase it.
        if reason == nil || (reason?.allowsAutomaticScoring == true && !incoming.allowsAutomaticScoring) {
            reason = incoming
        }
    }

    /// Drain accepted buffers before callers decide whether scoring is safe.
    func close() {
        finish(reason: .userStopped)
        queue.sync { lock.lock(); closed = true; lock.unlock() }
    }

    private struct BufferHandoff: @unchecked Sendable { let buffer: AVAudioPCMBuffer }
}
