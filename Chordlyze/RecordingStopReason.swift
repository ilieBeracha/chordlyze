import Foundation

/// Persisted with the take, so a relaunch cannot turn a partial recording
/// into an apparently completed performance.
enum RecordingStopReason: Codable, Equatable, Sendable {
    case completed
    case userStopped
    case interrupted
    case configurationChanged
    case engineStopped
    case writeFailed(String)

    var allowsAutomaticScoring: Bool {
        switch self {
        case .completed, .userStopped: return true
        default: return false
        }
    }

    var note: String? {
        switch self {
        case .completed, .userStopped: return nil
        case .interrupted: return "Recording was interrupted. Your partial take is saved; listen before analyzing it."
        case .configurationChanged: return "The audio configuration changed. Your partial take is saved; check your audio connection before recording again."
        case .engineStopped: return "The microphone stopped unexpectedly. Your partial take is saved; check your microphone before recording again."
        case .writeFailed(let detail): return "Recording could not be saved completely: \(detail). Any captured audio has been kept."
        }
    }
}
