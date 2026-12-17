@preconcurrency import AVFoundation
import Foundation

/// Records a practice take from the microphone to an .m4a file through one
/// AVAudioEngine tap, and hands the same samples to a listener so live
/// feedback and the recording share a sample-accurate timeline: the
/// listener's sample time is the frame's position in the file.
@MainActor
final class TakeRecorder {
    typealias Listener = TakeRecordingWriter.Listener

    private var engine: AVAudioEngine?
    private let slot = WriterSlot()
    private let meter = InputMeter()
    var inputLevel: Double { meter.value }
    private var writer: TakeRecordingWriter? { slot.current }
    private var observers: [NSObjectProtocol] = []
    private(set) var fileURL: URL?
    private(set) var sampleRate: Double = 0
    private var lastStopReason: RecordingStopReason?
    private var audioGeneration = UUID()
    var stopReason: RecordingStopReason? {
        writer?.stopReason ?? (writer != nil && engine?.isRunning != true ? .engineStopped : lastStopReason)
    }

    /// False once the take reached `maxDuration` or the engine stopped.
    var isRecording: Bool { engine?.isRunning == true && writer?.finished == false }

    private static let sessionOptions: AVAudioSession.CategoryOptions = [.defaultToSpeaker, .allowBluetoothA2DP, .mixWithOthers]

    /// The route the take will actually use. Spotify practice needs an
    /// output other than the phone's own speaker or earpiece, or the
    /// microphone records the song itself.
    ///
    /// The session is configured and activated exactly as recording will
    /// use it before the route is read: an inactive session, or one left in
    /// the drill's record-only category, reports a route that has nothing
    /// to do with where a take would play.
    struct Route {
        let outputs: [String]
        let headphones: Bool
    }

    static func recordingRoute() throws -> Route {
        #if targetEnvironment(simulator)
        return Route(outputs: ["Simulator"], headphones: true)  // No real audio routes.
        #else
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(.playAndRecord, mode: .default, options: sessionOptions)
        try session.setActive(true)
        let outputs = session.currentRoute.outputs
        let headphones = !outputs.isEmpty && outputs.allSatisfy {
            $0.portType != .builtInSpeaker && $0.portType != .builtInReceiver
        }
        return Route(outputs: outputs.map(\.portName), headphones: headphones)
        #endif
    }

    func requestPermission() async -> Bool {
        await AVAudioApplication.requestRecordPermission()
    }

    /// Opens the microphone without writing anything, so the recording route
    /// is already live before Spotify starts. Starting input later, with
    /// Bluetooth headphones, interrupts other audio for a moment; done here,
    /// there is nothing to interrupt when the take begins. Idempotent.
    func prime() throws {
        if engine?.isRunning == true { return }
        let session = AVAudioSession.sharedInstance()
        // playAndRecord (not record) so a running metronome keeps clicking;
        // mixWithOthers so activating the session doesn't pause Spotify.
        try session.setCategory(.playAndRecord, mode: .default, options: Self.sessionOptions)
        try session.setActive(true)

        let engine = AVAudioEngine()
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        guard format.channelCount > 0, format.sampleRate > 0, format.commonFormat == .pcmFormatFloat32,
              !format.isInterleaved else { throw DrillConfigurationError.unsupportedSampleRate }
        let slot = self.slot
        let meter = self.meter
        input.installTap(onBus: 0, bufferSize: 2048, format: format) { buffer, _ in
            meter.update(buffer)
            slot.current?.append(buffer)
        }
        engine.prepare()
        do { try engine.start() } catch {
            input.removeTap(onBus: 0)
            try? session.setActive(false, options: .notifyOthersOnDeactivation)
            throw error
        }
        self.engine = engine
        sampleRate = format.sampleRate
        let generation = UUID()
        audioGeneration = generation
        observers.append(NotificationCenter.default.addObserver(forName: AVAudioSession.interruptionNotification,
            object: nil, queue: .main) { [weak self] notification in
                guard let raw = notification.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
                      raw == AVAudioSession.InterruptionType.began.rawValue else { return }
                Task { @MainActor [weak self] in
                    guard self?.audioGeneration == generation else { return }
                    self?.writer?.finish(reason: .interrupted)
                }
            })
        observers.append(NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange,
            object: engine, queue: .main) { [weak self] _ in
                Task { @MainActor [weak self] in
                    guard self?.audioGeneration == generation else { return }
                    self?.writer?.finish(reason: .configurationChanged)
                }
            })
    }

    /// Begins writing the take. Primes the microphone first if needed; when
    /// already primed, the first written frame is the next one captured.
    func start(maxDuration: TimeInterval, at url: URL, listener: Listener? = nil) throws {
        try prime()
        guard slot.current == nil else { throw CocoaError(.fileWriteUnknown) }
        let mono = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: sampleRate, channels: 1, interleaved: false)!
        let file = try AVAudioFile(forWriting: url, settings: [
            AVFormatIDKey: kAudioFormatMPEG4AAC,
            AVSampleRateKey: sampleRate,
            AVNumberOfChannelsKey: 1,
            AVEncoderAudioQualityKey: AVAudioQuality.high.rawValue,
        ], commonFormat: .pcmFormatFloat32, interleaved: false)
        lastStopReason = nil
        slot.current = TakeRecordingWriter(format: mono, limit: Int64(maxDuration * sampleRate), listener: listener) {
            try file.write(from: $0)
        }
        fileURL = url
    }

    /// Stops recording and returns the captured file; nil if nothing was
    /// started. The file is the caller's to delete.
    func stop(reason: RecordingStopReason = .userStopped) -> URL? {
        let stopped = stopReason ?? reason
        audioGeneration = UUID()
        let writer = slot.current
        writer?.finish(reason: stopped)
        observers.forEach(NotificationCenter.default.removeObserver)
        observers.removeAll()
        if let engine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
        }
        engine = nil
        meter.reset()
        slot.current = nil
        writer?.close()
        if let writer { lastStopReason = writer.stopReason }
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        defer { fileURL = nil }
        return fileURL
    }

    private final class InputMeter: @unchecked Sendable {
        private let lock = NSLock()
        private var level = 0.0
        var value: Double { lock.lock(); defer { lock.unlock() }; return level }
        func reset() { lock.lock(); level = 0; lock.unlock() }
        func update(_ buffer: AVAudioPCMBuffer) {
            guard let samples = buffer.floatChannelData?[0], buffer.frameLength > 0 else { return }
            var squareSum: Float = 0
            for index in 0..<Int(buffer.frameLength) { squareSum += samples[index] * samples[index] }
            let rms = sqrt(Double(squareSum) / Double(buffer.frameLength))
            // Show soft input that the detector can hear (down to ~−78 dBFS).
            // The old −60 dB floor displayed silence for valid quiet chords.
            let normalized = max(0, min(1, (20 * log10(max(rms, 0.000001)) + 90) / 90))
            lock.lock(); level = normalized; lock.unlock()
        }
    }

    /// The tap reads the current writer through this lock; nil while primed
    /// but not yet recording.
    private final class WriterSlot: @unchecked Sendable {
        private let lock = NSLock()
        private var writer: TakeRecordingWriter?
        var current: TakeRecordingWriter? {
            get { lock.lock(); defer { lock.unlock() }; return writer }
            set { lock.lock(); writer = newValue; lock.unlock() }
        }
    }

}
