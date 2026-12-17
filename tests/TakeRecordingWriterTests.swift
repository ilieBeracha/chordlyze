import AVFoundation
import Foundation

private final class Captures: @unchecked Sendable {
    var written: [Int] = []
    var heard: [Int64] = []
}

@main struct TakeRecordingWriterTests {
    static func main() throws {
        let format = AVAudioFormat(standardFormatWithSampleRate: 44100, channels: 1)!
        func buffer(_ frames: Int) -> AVAudioPCMBuffer {
            let value = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames))!
            value.frameLength = value.frameCapacity
            value.floatChannelData![0].initialize(repeating: 0.05, count: frames)
            return value
        }

        let captured = Captures()
        let complete = TakeRecordingWriter(format: format, limit: 150,
            listener: { _, position, _ in captured.heard.append(position) },
            write: { captured.written.append(Int($0.frameLength)) })
        complete.append(buffer(100)); complete.append(buffer(100)); complete.append(buffer(100))
        complete.close()
        precondition(complete.stopReason == .completed && captured.written == [100, 50])
        precondition(captured.heard == [0, 100], "Feedback only observes the audio that was written")

        for reason: RecordingStopReason in [.userStopped, .interrupted, .configurationChanged, .engineStopped] {
            let partial = Captures()
            let writer = TakeRecordingWriter(format: format, limit: 1000,
                write: { partial.written.append(Int($0.frameLength)) })
            writer.append(buffer(100)); writer.finish(reason: reason)
            writer.append(buffer(100)); writer.close(); writer.finish(reason: .userStopped)
            precondition(writer.stopReason == reason && partial.written == [100])
            precondition(reason.allowsAutomaticScoring == (reason == .userStopped))
            precondition((reason.note == nil) == reason.allowsAutomaticScoring)
        }

        // Hold encoding while all frames reach the nominal duration. A disk
        // error must override "completed", skip later buffers and feedback.
        let gate = DispatchSemaphore(value: 0)
        let failure = Captures()
        let broken = TakeRecordingWriter(format: format, limit: 200,
            listener: { _, position, _ in failure.heard.append(position) }, write: { _ in
                gate.wait()
                failure.written.append(100)
                throw NSError(domain: NSCocoaErrorDomain, code: NSFileWriteOutOfSpaceError,
                              userInfo: [NSLocalizedDescriptionKey: "Storage full"])
            })
        broken.append(buffer(100)); broken.append(buffer(100))
        precondition(broken.stopReason == .completed)
        gate.signal(); broken.close()
        precondition(broken.stopReason == .writeFailed("Storage full"))
        precondition(failure.written == [100] && failure.heard.isEmpty)
        broken.finish(reason: .completed)
        precondition(!broken.stopReason!.allowsAutomaticScoring && broken.stopReason!.note!.contains("Storage full"))

        for reason: RecordingStopReason in [.completed, .userStopped, .interrupted, .configurationChanged,
                                             .engineStopped, .writeFailed("Storage full")] {
            let saved = try JSONEncoder().encode(reason)
            let restored = try JSONDecoder().decode(RecordingStopReason.self, from: saved)
            precondition(restored == reason)
        }
        print("Recording writer passed: exact duration, partial audio, stop reasons, queued write failure, feedback and persistence")
    }
}
