import Foundation

enum Config { static let backendBaseURL = URL(string: "http://127.0.0.1:1")! }
struct Track {
    let id: String
    let isrc: String?
    let name: String
    let artistNames: String
    let durationMs: Int?
}

@main struct PracticeTakeTests {
    @MainActor static func main() async throws {
        let calibrated = try PracticePlan(start: 10, end: 110, timingScale: 1.04, chartRevision: "personal-chart")
        precondition(abs(calibrated.position(elapsed: 52) - 60) < 1e-8)
        precondition(abs(calibrated.recordingDuration - 104) < 1e-8)
        let restored = try JSONDecoder().decode(PracticePlan.self, from: JSONEncoder().encode(calibrated))
        precondition(restored == calibrated && restored.timingScale == 1.04 && restored.chartRevision == "personal-chart")
        let legacyPlan = try JSONDecoder().decode(PracticePlan.self, from: Data("{\"start\":10,\"end\":110,\"rate\":1,\"transpose\":0,\"capo\":0}".utf8))
        precondition(legacyPlan.chartRevision == nil && legacyPlan.chartRate == 1 && legacyPlan.recordingDuration == 100)
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let song = SongDescriptor(trackID: "test-song", title: "Test song", artist: "Test artist")
        let plan = try PracticePlan(start: 20, end: 40, rate: 0.5, transpose: 2, capo: 3)
        precondition(plan.recordingDuration == 40)
        precondition(plan.position(elapsed: 10) == 25 && plan.position(elapsed: 100) == 40)
        precondition(plan.beats([10, 20, 21, 22, 40, 41]) == [0, 2, 4])
        let capped = try PracticePlan(start: 0, end: 1000, rate: 0.5)
        precondition(capped.recordingDuration == 600)
        // Playing along has no file-size cap; its clock still follows the
        // chosen pace and timing calibration, including the last passage.
        let listening = try PracticePlan(start: 0, end: 1000, rate: 0.5, timingScale: 1.04, limitRecordingDuration: false)
        precondition(listening.end == 1000 && abs(listening.recordingDuration - 2080) < 1e-8)
        precondition(abs(listening.position(elapsed: 1040) - 500) < 1e-8)
        precondition(listening.position(elapsed: 3000) == 1000)
        for (start, end, rate) in [(0.0, 0.0, 1.0), (-1, 4, 1), (0, 4, 0), (0, 4, 1.5), (.nan, 4, 1), (0, .infinity, 1)] {
            do { _ = try PracticePlan(start: start, end: end, rate: rate); fatalError("Invalid plan accepted") }
            catch {}
        }
        let expectedReport = try JSONDecoder().decode(BackendClient.PracticeReport.self, from: Data("""
        {"take_id":"test","accuracy":1,"avg_lag":0,"comparison":"root_quality",
         "transpose":2,"playback_rate":0.5,"per_chord":[],"transitions":[],"sections":[]}
        """.utf8))
        var attempts = 0
        let store = PracticeTakeStore(directory: root) { url, take in
            let captured = try Data(contentsOf: url)
            precondition(captured == Data("recorded audio".utf8))
            precondition(take.plan == plan && take.song == song)
            attempts += 1
            throw URLError(.notConnectedToInternet)
        }
        let take = try store.prepare(song: song, plan: plan)
        let audio = store.audioURL(take)
        try Data("recorded audio".utf8).write(to: audio)
        // Simulate process death before finish: the prewritten metadata and
        // audio must be sufficient to recover and accurately resubmit the take.
        let recovered = PracticeTakeStore(directory: root) { _, take in
            precondition(take.plan == plan)
            return expectedReport
        }
        precondition(recovered.takes.count == 1 && recovered.takes[0].note?.contains("interrupted") == true)
        precondition(recovered.recordings(for: song.id).map(\.id) == [take.id])
        precondition(recovered.recordings(for: "another-recording").isEmpty)
        precondition(recovered.recordings(matching: "  TEST SONG  ").map(\.id) == [take.id])
        precondition(recovered.recordings(matching: "artist").map(\.id) == [take.id])
        precondition(recovered.recordings(matching: "no such song").isEmpty)
        precondition(recovered.recordings(for: "another-recording", matching: "Test song").isEmpty,
                     "Title search cannot leak another song's recordings into its page")
        try store.finish(take, note: "Spotify paused; partial take saved.")
        do { _ = try await store.score(store.takes[0]); fatalError("Upload should fail") }
        catch { precondition(error is URLError) }
        precondition(attempts == 1 && store.uploading.isEmpty)
        precondition(FileManager.default.fileExists(atPath: audio.path))
        precondition(store.takes.count == 1 && store.takes[0].report == nil)
        recovered.reload()
        try store.finish(take, stopReason: .writeFailed("Storage full"))
        recovered.reload()
        precondition(recovered.takes[0].stopReason == .writeFailed("Storage full"))
        precondition(recovered.takes[0].note?.contains("Storage full") == true,
                     "A failed recording retains its reason across relaunch")
        let report = try await recovered.score(recovered.takes[0])
        precondition(report.accuracy == 1 && recovered.uploading.isEmpty)
        let reopened = PracticeTakeStore(directory: root)
        precondition(reopened.takes[0].report?.playbackRate == 0.5)
        precondition(reopened.takes[0].report?.transpose == 2)
        precondition(reopened.takes[0].note?.contains("Storage full") == true && reopened.takes[0].stopReason == .writeFailed("Storage full"),
                     "Explicitly analyzing partial audio cannot erase its stop reason")
        precondition(FileManager.default.fileExists(atPath: audio.path), "Successful scoring preserves playback")

        // A second submit and delete cannot race an in-flight upload.
        var release: CheckedContinuation<Void, Never>?
        let delayed = PracticeTakeStore(directory: root) { _, _ in
            await withCheckedContinuation { release = $0 }
            return expectedReport
        }
        let scoring = Task { try await delayed.score(take) }
        for _ in 0..<100 where release == nil { await Task.yield() }
        precondition(release != nil && delayed.uploading.contains(take.id))
        do { try delayed.delete(take); fatalError("Deleted an uploading take") } catch {}
        do { _ = try await delayed.score(take); fatalError("Duplicate upload accepted") } catch {}
        release?.resume()
        _ = try await scoring.value
        try reopened.delete(take)
        precondition(!FileManager.default.fileExists(atPath: audio.path) && reopened.takes.isEmpty)

        // One corrupt metadata file must not hide healthy recordings.
        let valid = try store.prepare(song: song, plan: plan)
        try Data("recorded audio".utf8).write(to: store.audioURL(valid))
        let corrupt = root.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: corrupt, withIntermediateDirectories: true)
        try Data("broken".utf8).write(to: corrupt.appendingPathComponent("take.json"))
        store.reload()
        precondition(store.takes.count == 1 && store.error != nil)
        let otherSong = SongDescriptor(trackID: "different-edition", title: song.title, artist: song.artist)
        let otherTake = try store.prepare(song: otherSong, plan: plan)
        try Data("another recording".utf8).write(to: store.audioURL(otherTake))
        try store.finish(otherTake)
        precondition(store.recordings().count == 2, "Library includes every healthy local take")
        precondition(store.recordings(for: song.id).map(\.id) == [valid.id], "Identical titles cannot mix editions")
        precondition(store.recordings(for: otherSong.id).map(\.id) == [otherTake.id])
        precondition(store.recordings(matching: song.title).count == 2, "Library search includes both matching editions")
        try store.delete(otherTake)
        precondition(store.recordings(for: otherSong.id).isEmpty && store.recordings().count == 1,
                     "Deletion updates both song and Library recording lists")
        print("Practice take tests passed: range/pace mapping, interrupted recovery, offline retry, report persistence, upload races, deletion and corrupt metadata isolation")
    }
}
