#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
practice_test_dir=$(mktemp -d "${TMPDIR:-/tmp}/chordlyze-practice-tests.XXXXXX")
trap 'rm -rf "$practice_test_dir"' EXIT
swiftc -module-cache-path "$practice_test_dir/module-cache" \
  Chordlyze/Chord.swift Chordlyze/SheetModel.swift Chordlyze/BackendClient.swift Chordlyze/SongTab.swift Chordlyze/RecordingStopReason.swift Chordlyze/PracticeTakeStore.swift \
  tests/PracticeTakeTests.swift -o "$practice_test_dir/takes"
"$practice_test_dir/takes"
swiftc -module-cache-path "$practice_test_dir/module-cache" \
  Chordlyze/RecordingStopReason.swift Chordlyze/TakeRecordingWriter.swift \
  tests/TakeRecordingWriterTests.swift -o "$practice_test_dir/writer"
"$practice_test_dir/writer"
swiftc -module-cache-path "$practice_test_dir/module-cache" \
  Chordlyze/Chord.swift Chordlyze/SheetModel.swift Chordlyze/BackendClient.swift Chordlyze/SongTab.swift \
  tests/PracticeReportContract.swift -o "$practice_test_dir/report"
swiftc -module-cache-path "$practice_test_dir/module-cache" \
  Chordlyze/Chord.swift Chordlyze/SheetModel.swift Chordlyze/BackendClient.swift Chordlyze/SongTab.swift Chordlyze/PracticeFeedback.swift \
  tests/PracticeFeedbackTests.swift -o "$practice_test_dir/feedback"
"$practice_test_dir/feedback"
swiftc -O -module-cache-path "$practice_test_dir/module-cache" \
  Chordlyze/Chord.swift Chordlyze/SheetModel.swift Chordlyze/BackendClient.swift Chordlyze/SongTab.swift \
  Chordlyze/ChordDrillDetector.swift Chordlyze/PracticeFeedback.swift \
  tests/support/RenderedChords.swift tests/PracticeDetectionTests.swift -o "$practice_test_dir/detection"
"$practice_test_dir/detection"
"$practice_test_dir/report"

swiftc -module-cache-path "$practice_test_dir/module-cache" \
  Chordlyze/Metronome.swift tests/MetronomeLifecycleTests.swift -o "$practice_test_dir/metronome"
"$practice_test_dir/metronome"
