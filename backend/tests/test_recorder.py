"""Unit tests for recorder pure functions."""
import asyncio
import sys
import wave
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from services.recorder import (
    _is_real_name,
    _effective_speaker_timeline,
    _speaker_for_segment,
    _record_speaker_observation,
    _speaker_attribution_ratio,
    _build_transcript,
    _transcription_hints,
    _confirm_audio_capture_started,
    _fmt_time,
    _find_pids_with_environment,
    _collect_runtime_snapshot,
    _close_browser_runtime,
    _create_pulse_sink,
    _click_visible_join_button,
    _dismiss_join_overlays,
    _ensure_prejoin_camera_off,
    _fill_guest_name,
    _ensure_silent_fake_audio_file,
    _is_join_confirmed,
    _telemost_call_state,
    _visible_telemost_participant_count,
    _SYNTHETIC_CAMERA_INIT_SCRIPT,
)
from services import recorder
from tests.e2e.test_speaker import _wait_for_join_control


class TestParticipantPresence:
    def test_visible_join_counter_detects_real_participant_without_names(self):
        state = {"labels": [
            "[private-join iframe] участники участники участники2",
            "[private-join iframe] открыть чат чат",
        ]}
        assert _visible_telemost_participant_count(state) == 2
        assert _visible_telemost_participant_count({"labels": ["участники1"]}) == 1
        assert _visible_telemost_participant_count({"labels": ["открыть чат"]}) is None

    def test_new_iframe_names_and_count_are_used(self):
        frame = _JoinSurface("https://telemost.yandex.ru/private-join/test", state={
            "names": ["Protocaller", "Анна"], "count": 2,
        })
        snapshot = asyncio.run(recorder._participant_snapshot(_JoinPage(frames=[frame])))
        assert snapshot["presence"] == "present"
        assert snapshot["names"] == {"Анна"}
        assert snapshot["count"] == 2

    def test_active_speaker_is_read_from_new_iframe(self):
        frame = _JoinSurface(
            "https://telemost.yandex.ru/private-join/test",
            state=["Анна", "Protocaller"],
        )
        speakers = asyncio.run(recorder._get_active_speakers(_JoinPage(frames=[frame])))
        assert speakers == ["Анна"]

    def test_active_speakers_are_deduplicated_across_surfaces(self):
        frame = _JoinSurface(
            "https://telemost.yandex.ru/private-join/test",
            state=["Анна", "Борис"],
        )
        page = _JoinPage(frames=[frame], state=["Анна"])
        assert asyncio.run(recorder._get_active_speakers(page)) == ["Анна", "Борис"]

    def test_no_matching_dom_is_unknown_not_empty(self):
        snapshot = asyncio.run(recorder._participant_snapshot(_JoinPage()))
        assert snapshot["presence"] == "unknown"
        assert snapshot["ended"] is False

    def test_visible_end_screen_stops_after_repeated_confirmation(self, monkeypatch):
        elapsed = [0]

        async def advance(seconds):
            elapsed[0] += seconds

        monkeypatch.setattr(recorder.asyncio, "sleep", advance)
        monkeypatch.setattr(recorder.time, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(recorder.config, "PARTICIPANT_POLL_INTERVAL", 30)
        monkeypatch.setattr(recorder.config, "EMPTY_POLLS_TO_END", 3)
        monkeypatch.setattr(recorder, "_participant_snapshot", AsyncMock(return_value={
            "presence": "unknown", "count": None, "names": set(),
            "errors": [], "ended": True,
        }))
        reasons = []
        result = asyncio.run(recorder._wait_for_meeting_end(
            _JoinPage(), {"Анна"}, on_end=lambda reason, present: reasons.append((reason, present)),
        ))
        assert result is True
        assert elapsed[0] == 90
        assert reasons == [("meeting_ended", True)]

    def test_missing_counter_with_visible_call_controls_keeps_live_meeting(self, monkeypatch):
        elapsed = [0]

        async def advance(seconds):
            elapsed[0] += seconds

        monkeypatch.setattr(recorder.asyncio, "sleep", advance)
        monkeypatch.setattr(recorder.time, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(recorder.config, "MAX_RECORDING_HOURS", 1)
        monkeypatch.setattr(recorder.config, "PARTICIPANT_POLL_INTERVAL", 30)
        monkeypatch.setattr(recorder, "_participant_snapshot", AsyncMock(return_value={
            "presence": "unknown", "count": None, "names": set(),
            "errors": [], "ended": False,
        }))
        monkeypatch.setattr(recorder, "_telemost_call_state", AsyncMock(return_value={
            "has_leave": True, "has_mic": True, "has_join": False,
            "has_name_input": False, "has_waiting_room": False,
            "in_call_signal_count": 2, "labels": ["Выйти из встречи"],
        }))
        asyncio.run(recorder._wait_for_meeting_end(_JoinPage(), {"Анна"}))
        assert elapsed[0] == 3630

    def test_repeated_return_to_guest_join_stops_only_that_recording(self, monkeypatch):
        elapsed = [0]

        async def advance(seconds):
            elapsed[0] += seconds

        monkeypatch.setattr(recorder.asyncio, "sleep", advance)
        monkeypatch.setattr(recorder.time, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(recorder.config, "PARTICIPANT_POLL_INTERVAL", 30)
        monkeypatch.setattr(recorder.config, "EMPTY_POLLS_TO_END", 3)
        monkeypatch.setattr(recorder, "_participant_snapshot", AsyncMock(return_value={
            "presence": "unknown", "count": None, "names": set(),
            "errors": [], "ended": False,
        }))
        monkeypatch.setattr(recorder, "_telemost_call_state", AsyncMock(return_value={
            "has_visible_prejoin": True, "has_join": True,
            "has_name_input": True, "has_leave": False,
            "has_waiting_room": False, "in_call_signal_count": 0,
        }))
        reasons = []
        assert asyncio.run(recorder._wait_for_meeting_end(
            _JoinPage(), {"Анна"}, meeting_id="only-this-one",
            on_end=lambda reason, present: reasons.append((reason, present)),
        ))
        assert elapsed[0] == 90
        assert reasons == [("returned_to_prejoin", True)]

    def test_return_to_telemost_home_is_a_real_end(self, monkeypatch):
        page = _JoinPage()
        page.url = "https://telemost.yandex.ru/"
        monkeypatch.setattr(recorder.asyncio, "sleep", AsyncMock())
        probe = AsyncMock()
        monkeypatch.setattr(recorder, "_participant_snapshot", probe)
        assert asyncio.run(recorder._wait_for_meeting_end(page, {"Анна"}))
        probe.assert_not_awaited()

    def test_hidden_names_do_not_override_counter(self):
        page = _JoinPage(state={"names": [], "count": 3})
        assert asyncio.run(recorder._participant_snapshot(page))["presence"] == "present"

    def test_single_guest_is_alone_even_if_bot_name_was_not_applied(self):
        page = _JoinPage(state={"names": ["Гость"], "count": 1})
        assert asyncio.run(recorder._participant_snapshot(page))["presence"] == "alone"

    def test_stale_prejoin_iframe_does_not_hide_live_participant_count(self):
        frame = _JoinSurface("https://telemost.yandex.ru/private-join/test", state={
            "prejoin": True, "count": None, "names": [],
        })
        page = _JoinPage(frames=[frame], state={"count": 2, "names": ["Анна"]})
        snapshot = asyncio.run(recorder._participant_snapshot(page))
        assert snapshot["presence"] == "present"
        assert snapshot["count"] == 2

    def test_one_failed_surface_cannot_prove_an_empty_room(self):
        frame = _JoinSurface("https://telemost.yandex.ru/private-join/test")
        frame.evaluate = AsyncMock(side_effect=RuntimeError("detached"))
        page = _JoinPage(frames=[frame], state={"count": 1})
        snapshot = asyncio.run(recorder._participant_snapshot(page))
        assert snapshot["presence"] == "unknown"
        assert snapshot["errors"]

    def test_repeated_partial_alone_evidence_ends_started_meeting(self, monkeypatch):
        elapsed = [0]

        async def advance(seconds):
            elapsed[0] += seconds

        monkeypatch.setattr(recorder.asyncio, "sleep", advance)
        monkeypatch.setattr(recorder.time, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(recorder.config, "PARTICIPANT_POLL_INTERVAL", 30)
        monkeypatch.setattr(recorder.config, "EMPTY_POLLS_TO_END", 3)
        monkeypatch.setattr(recorder, "_participant_snapshot", AsyncMock(return_value={
            "presence": "unknown",
            "count": 1,
            "names": set(),
            "errors": ["iframe: RuntimeError"],
        }))

        result = asyncio.run(recorder._wait_for_meeting_end(
            _JoinPage(), {"Анна"}, meeting_id="test-meeting"
        ))

        assert result is True
        assert elapsed[0] == 90

    def test_prejoin_does_not_count_as_confirmed_alone(self):
        page = _JoinPage(state={"count": 1, "prejoin": True})
        assert asyncio.run(recorder._participant_snapshot(page))["presence"] == "unknown"

    def test_visible_ended_screen_requires_repeated_confirmation(self, monkeypatch):
        elapsed = [0]
        async def advance(seconds):
            elapsed[0] += seconds
        monkeypatch.setattr(recorder.asyncio, "sleep", advance)
        monkeypatch.setattr(recorder.time, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(recorder.config, "PARTICIPANT_POLL_INTERVAL", 30)
        monkeypatch.setattr(recorder.config, "EMPTY_POLLS_TO_END", 3)
        monkeypatch.setattr(recorder, "_participant_snapshot", AsyncMock(return_value={
            "presence": "unknown", "count": None, "names": set(), "errors": [], "ended": True,
        }))
        monkeypatch.setattr(recorder, "_telemost_call_state", AsyncMock(return_value={}))
        reasons = []
        assert asyncio.run(recorder._wait_for_meeting_end(
            _JoinPage(), {"Анна"}, on_end=lambda reason, _: reasons.append(reason),
        ))
        assert elapsed[0] == 90
        assert reasons == ["meeting_ended"]

    def test_ended_screen_never_overrides_present_participants(self, monkeypatch):
        elapsed = [0]
        async def advance(seconds):
            elapsed[0] += seconds
        async def probe(_page):
            return {"presence": "present" if elapsed[0] <= 90 else "alone",
                    "count": 2 if elapsed[0] <= 90 else 1,
                    "names": set(), "errors": [], "ended": True}
        monkeypatch.setattr(recorder.asyncio, "sleep", advance)
        monkeypatch.setattr(recorder.time, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(recorder.config, "PARTICIPANT_POLL_INTERVAL", 30)
        monkeypatch.setattr(recorder.config, "EMPTY_POLLS_TO_END", 3)
        monkeypatch.setattr(recorder, "_participant_snapshot", probe)
        assert asyncio.run(recorder._wait_for_meeting_end(_JoinPage(), {"Анна"}))
        assert elapsed[0] >= 180

    def test_prolonged_blank_telemost_ui_ends_only_after_participants_seen(self, monkeypatch):
        elapsed = [0]
        async def advance(seconds):
            elapsed[0] += seconds
        monkeypatch.setattr(recorder.asyncio, "sleep", advance)
        monkeypatch.setattr(recorder.time, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(recorder.config, "PARTICIPANT_POLL_INTERVAL", 30)
        monkeypatch.setattr(recorder.config, "BLANK_POLLS_TO_END", 4)
        monkeypatch.setattr(recorder, "_participant_snapshot", AsyncMock(return_value={
            "presence": "unknown", "count": None, "names": set(), "errors": [], "ended": False,
        }))
        monkeypatch.setattr(recorder, "_telemost_call_state", AsyncMock(return_value={
            "has_leave": False, "has_mic": False, "has_join": False,
            "has_name_input": False, "has_waiting_room": False,
            "in_call_signal_count": 0, "labels": [], "surface_errors": [],
        }))
        reasons = []
        assert asyncio.run(recorder._wait_for_meeting_end(
            _JoinPage(), {"Анна"}, on_end=lambda reason, _: reasons.append(reason),
        ))
        assert elapsed[0] == 120
        assert reasons == ["blank_call_ui"]

    def test_join_counter_allows_blank_end_when_names_were_empty(self, monkeypatch):
        elapsed = [0]

        async def advance(seconds):
            elapsed[0] += seconds

        monkeypatch.setattr(recorder.asyncio, "sleep", advance)
        monkeypatch.setattr(recorder.time, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(recorder.config, "PARTICIPANT_POLL_INTERVAL", 30)
        monkeypatch.setattr(recorder.config, "BLANK_POLLS_TO_END", 6)
        monkeypatch.setattr(recorder, "_participant_snapshot", AsyncMock(return_value={
            "presence": "unknown", "count": None, "names": set(), "errors": [], "ended": False,
        }))
        monkeypatch.setattr(recorder, "_telemost_call_state", AsyncMock(return_value={
            "has_leave": False, "has_mic": True, "has_join": False,
            "has_name_input": False, "has_waiting_room": False,
            "in_call_signal_count": 0, "labels": [], "surface_errors": [],
        }))
        reasons = []
        assert asyncio.run(recorder._wait_for_meeting_end(
            _JoinPage(), set(), participant_seen_at_join=True,
            on_end=lambda reason, _: reasons.append(reason),
        ))
        assert elapsed[0] == 180
        assert reasons == ["blank_call_ui"]

    def test_visible_call_control_prevents_blank_end(self, monkeypatch):
        elapsed = [0]
        async def advance(seconds):
            elapsed[0] += seconds
        monkeypatch.setattr(recorder.asyncio, "sleep", advance)
        monkeypatch.setattr(recorder.time, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(recorder.config, "MAX_RECORDING_HOURS", 0.03)
        monkeypatch.setattr(recorder.config, "PARTICIPANT_POLL_INTERVAL", 30)
        monkeypatch.setattr(recorder.config, "BLANK_POLLS_TO_END", 2)
        monkeypatch.setattr(recorder, "_participant_snapshot", AsyncMock(return_value={
            "presence": "unknown", "count": None, "names": set(), "errors": [], "ended": False,
        }))
        monkeypatch.setattr(recorder, "_telemost_call_state", AsyncMock(return_value={
            "has_leave": True, "has_mic": False, "has_join": False,
            "has_name_input": False, "has_waiting_room": False,
            "in_call_signal_count": 0, "labels": ["Выйти"],
        }))
        reasons = []
        assert asyncio.run(recorder._wait_for_meeting_end(
            _JoinPage(), {"Анна"}, on_end=lambda reason, _: reasons.append(reason),
        ))
        assert reasons == ["max_duration"]

    @pytest.mark.parametrize("mode", ["present", "unknown", "alone", "interrupted_empty"])
    def test_end_detection_with_virtual_clock(self, monkeypatch, mode):
        from datetime import datetime, timezone, timedelta
        start = datetime(2026, 9, 22, 11, tzinfo=timezone.utc)
        elapsed = [0]

        async def advance(seconds):
            elapsed[0] += seconds

        async def probe(page):
            if mode == "interrupted_empty":
                state = "unknown" if elapsed[0] == 60 else "alone"
            else:
                state = mode if elapsed[0] <= 15 * 60 else "alone"
            return {"presence": state, "count": {"present": 2, "alone": 1}.get(state), "names": set(), "errors": []}

        class Clock:
            @staticmethod
            def now(tz):
                return start + timedelta(seconds=elapsed[0])

        monkeypatch.setattr(recorder.asyncio, "sleep", advance)
        monkeypatch.setattr(recorder.time, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(recorder, "datetime", Clock)
        monkeypatch.setattr(recorder, "_participant_snapshot", probe)
        monkeypatch.setattr(recorder.config, "PARTICIPANT_POLL_INTERVAL", 30)
        monkeypatch.setattr(recorder.config, "EMPTY_POLLS_TO_END", 3)
        initial = {"Анна"} if mode == "interrupted_empty" else set()
        result = asyncio.run(recorder._wait_for_meeting_end(_JoinPage(), initial, start))
        assert elapsed[0] == {"present": 990, "unknown": 990, "alone": 660, "interrupted_empty": 150}[mode]
        assert result is (mode in ("present", "interrupted_empty"))

    def test_unknown_state_still_respects_hard_deadline(self, monkeypatch):
        elapsed = [0]

        async def advance(seconds):
            elapsed[0] += seconds

        monkeypatch.setattr(recorder.asyncio, "sleep", advance)
        monkeypatch.setattr(recorder.time, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(recorder.config, "MAX_RECORDING_HOURS", 1)
        monkeypatch.setattr(recorder.config, "PARTICIPANT_POLL_INTERVAL", 30)
        monkeypatch.setattr(recorder, "_participant_snapshot", AsyncMock(return_value={
            "presence": "unknown", "count": None, "names": set(), "errors": [],
        }))
        asyncio.run(recorder._wait_for_meeting_end(_JoinPage(), set()))
        assert elapsed[0] == 3630

    def test_names_seen_after_join_are_retained_for_protocol(self, monkeypatch):
        from datetime import datetime, timezone, timedelta
        start = datetime(2026, 9, 23, 11, tzinfo=timezone.utc)
        elapsed = [0]
        participants = set()
        states = iter([
            {"presence": "present", "count": 2, "names": {"Анна"}, "errors": []},
            {"presence": "alone", "count": 1, "names": set(), "errors": []},
            {"presence": "alone", "count": 1, "names": set(), "errors": []},
            {"presence": "alone", "count": 1, "names": set(), "errors": []},
        ])

        async def advance(seconds):
            elapsed[0] += seconds

        class Clock:
            @staticmethod
            def now(tz):
                return start + timedelta(seconds=elapsed[0])

        monkeypatch.setattr(recorder.asyncio, "sleep", advance)
        monkeypatch.setattr(recorder.time, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(recorder, "datetime", Clock)
        monkeypatch.setattr(recorder, "_participant_snapshot", AsyncMock(side_effect=states))
        monkeypatch.setattr(recorder.config, "PARTICIPANT_POLL_INTERVAL", 30)
        monkeypatch.setattr(recorder.config, "EMPTY_POLLS_TO_END", 3)

        assert asyncio.run(recorder._wait_for_meeting_end(_JoinPage(), participants, start))
        assert participants == {"Анна"}


def test_synthetic_camera_preserves_real_audio_capture():
    assert "kind === 'videoinput'" in _SYNTHETIC_CAMERA_INIT_SCRIPT
    assert "nativeGetUserMedia({ audio: constraints.audio, video: false })" in (
        _SYNTHETIC_CAMERA_INIT_SCRIPT
    )
    assert "--use-fake-device-for-media-stream" not in _SYNTHETIC_CAMERA_INIT_SCRIPT


def test_telemost_probes_ignore_controls_covered_by_guest_overlay():
    surface = AsyncMock()
    asyncio.run(recorder._telemost_surface_state(surface))
    assert "document.elementFromPoint" in surface.evaluate.await_args.args[0]
    assert "document.elementFromPoint" in recorder._PARTICIPANT_SNAPSHOT_SCRIPT


def test_silent_fake_audio_file_is_valid_and_reused(tmp_path):
    path = tmp_path / "silence.wav"

    created = _ensure_silent_fake_audio_file(path)
    original_size = created.stat().st_size
    reused = _ensure_silent_fake_audio_file(path)

    assert reused == created
    assert reused.stat().st_size == original_size
    with wave.open(str(created), "rb") as source:
        assert source.getnchannels() == 1
        assert source.getsampwidth() == 2
        assert source.getframerate() == 16_000
        assert source.getnframes() == 80_000


class TestRecorderProcessCleanup:
    def test_finds_only_process_with_exact_meeting_sink(self, tmp_path):
        proc = tmp_path / "proc"
        (proc / "101").mkdir(parents=True)
        (proc / "102").mkdir()
        (proc / "not-a-pid").mkdir()
        (proc / "101" / "environ").write_bytes(
            b"DISPLAY=:99\0PULSE_SINK=meet_target\0"
        )
        (proc / "102" / "environ").write_bytes(
            b"DISPLAY=:99\0PULSE_SINK=meet_other\0"
        )

        assert _find_pids_with_environment(
            "PULSE_SINK=meet_target", proc
        ) == [101]

    def test_runtime_snapshot_counts_browser_and_audio_processes(self, tmp_path):
        proc = tmp_path / "proc"
        proc.mkdir()
        (proc / "loadavg").write_text(
            "0.10 0.20 0.30 1/10 1\n", encoding="utf-8"
        )
        for pid, name in (("101", "chrome"), ("102", "chrome"), ("103", "ffmpeg")):
            (proc / pid).mkdir()
            (proc / pid / "comm").write_text(name, encoding="utf-8")

        result = _collect_runtime_snapshot(proc)

        assert "load=0.10 0.20 0.30 1/10 1" in result
        assert "chrome:2" in result
        assert "ffmpeg:1" in result

    def test_successful_playwright_close_still_sweeps_detached_children(
        self, monkeypatch
    ):
        browser = AsyncMock()
        playwright = AsyncMock()
        sweep = AsyncMock()
        monkeypatch.setattr(recorder, "_terminate_stuck_browser", sweep)

        asyncio.run(
            _close_browser_runtime(browser, playwright, "meet_target")
        )

        browser.close.assert_awaited_once()
        playwright.stop.assert_awaited_once()
        sweep.assert_awaited_once_with("meet_target")

    def test_failed_playwright_close_still_sweeps_detached_children(
        self, monkeypatch
    ):
        browser = AsyncMock()
        browser.close.side_effect = RuntimeError("close failed")
        sweep = AsyncMock()
        monkeypatch.setattr(recorder, "_terminate_stuck_browser", sweep)

        asyncio.run(_close_browser_runtime(browser, None, "meet_target"))

        sweep.assert_awaited_once_with("meet_target")

    def test_chromium_crash_reporting_is_disabled(self):
        source = Path(recorder.__file__).read_text(encoding="utf-8")

        assert '"--disable-breakpad"' in source
        assert '"--disable-crash-reporter"' in source


class _Seg:
    """Minimal stand-in for a faster-whisper segment (has start/end/text)."""
    def __init__(self, start, end, text, words=None):
        self.start = start
        self.end = end
        self.text = text
        self.words = words


class _Word:
    def __init__(self, start, end, word):
        self.start = start
        self.end = end
        self.word = word


class TestIsRealName:
    def test_normal_name(self):
        assert _is_real_name("Oksana Komleva")
        assert _is_real_name("Иван Петров")

    def test_rejects_ui_noise(self):
        assert not _is_real_name("Подключиться")
        assert not _is_real_name("Ваше имя на встрече")
        assert not _is_real_name("Protocaller")
        assert not _is_real_name("Включить камеру")

    def test_rejects_too_short(self):
        assert not _is_real_name("A")
        assert not _is_real_name("")

    def test_rejects_too_long(self):
        assert not _is_real_name("X" * 61)

    def test_rejects_digits_only(self):
        assert not _is_real_name("12345")
        assert not _is_real_name("---")


class TestEffectiveSpeakerTimeline:
    def test_existing_timeline_kept(self):
        tl = [(0.0, "Alice"), (5.0, "Bob")]
        assert _effective_speaker_timeline(tl, {"Alice", "Bob"}) == tl

    def test_single_participant_fallback(self):
        result = _effective_speaker_timeline([], {"Alice", "Protocaller"})
        assert result == [(0.0, "Alice")]

    def test_empty_when_multiple_no_timeline(self):
        result = _effective_speaker_timeline([], {"Alice", "Bob"})
        assert result == []


class TestSpeakerForSegment:
    def test_majority_overlap_wins(self):
        # 8–14s: 2s under A (8–10), 4s under B (10–14) → B
        tl = [(0.0, "Alice"), (10.0, "Bob")]
        assert _speaker_for_segment(8.0, 14.0, tl) == "Bob"

    def test_fully_inside_one_speaker(self):
        tl = [(0.0, "Alice"), (10.0, "Bob")]
        assert _speaker_for_segment(1.0, 4.0, tl) == "Alice"

    def test_before_first_event_is_unknown(self):
        assert _speaker_for_segment(0.0, 2.0, [(5.0, "Alice")]) == "Участник"

    def test_empty_timeline_is_unknown(self):
        assert _speaker_for_segment(0.0, 5.0, []) == "Участник"

    def test_explicit_silence_closes_previous_speaker(self):
        tl = [(0.0, "Alice"), (5.0, None)]
        assert _speaker_for_segment(6.0, 8.0, tl) == "Участник"

    def test_unknown_interval_can_win_majority_overlap(self):
        tl = [(0.0, "Alice"), (2.0, None), (9.0, "Bob")]
        assert _speaker_for_segment(1.0, 8.0, tl) == "Участник"


class TestRecordSpeakerObservation:
    def test_empty_probe_does_not_erase_last_reliable_speaker(self):
        timeline = [(1.0, "Alice")]
        _record_speaker_observation(timeline, [], 2.0)
        assert timeline == [(1.0, "Alice")]

    def test_ambiguous_probe_does_not_create_unknown_fragment(self):
        timeline = [(1.0, "Alice")]
        _record_speaker_observation(timeline, ["Alice", "Bob"], 2.0)
        assert timeline == [(1.0, "Alice")]

    def test_unambiguous_change_is_recorded_once(self):
        timeline = [(1.0, "Alice")]
        _record_speaker_observation(timeline, ["Bob"], 2.0)
        _record_speaker_observation(timeline, ["Bob"], 3.0)
        assert timeline == [(1.0, "Alice"), (2.0, "Bob")]


class TestBuildTranscript:
    def test_same_speaker_short_gap_merges(self):
        # Same speaker, gap 1s (<4s) → merged into a single block.
        segments = [_Seg(0.0, 1.0, "Hello"), _Seg(2.0, 3.0, "World")]
        result = _build_transcript(segments, [(0.0, "Alice")])
        assert "Alice:" in result
        assert "Hello" in result and "World" in result
        assert result.count("Alice:") == 1

    def test_speaker_change(self):
        segments = [_Seg(0.0, 1.0, "Hi"), _Seg(10.0, 11.0, "Reply")]
        tl = [(0.0, "Alice"), (5.0, "Bob")]
        result = _build_transcript(segments, tl)
        assert "Alice: Hi" in result
        assert "Bob: Reply" in result

    def test_word_timestamps_split_one_segment_between_speakers(self):
        segments = [_Seg(0.0, 4.0, "Привет Пока", [
            _Word(0.0, 1.0, "Привет"),
            _Word(3.0, 4.0, "Пока"),
        ])]
        result = _build_transcript(segments, [(0.0, "Alice"), (2.0, "Bob")])
        assert "Alice: Привет" in result
        assert "Bob: Пока" in result

    def test_word_punctuation_has_no_space_before_comma(self):
        segments = [_Seg(0.0, 2.0, "Привет, мир", [
            _Word(0.0, 0.5, "Привет"),
            _Word(0.5, 0.6, ","),
            _Word(0.7, 1.0, "мир"),
        ])]
        result = _build_transcript(segments, [(0.0, "Alice")])
        assert "Привет, мир" in result

    def test_no_speaker_timeline_preserves_segment_formatting(self):
        segments = [_Seg(0.0, 2.0, "«Привет» — мир!", [
            _Word(0.0, 0.5, "«Привет»"),
            _Word(0.7, 1.0, "— мир!"),
        ])]
        result = _build_transcript(segments, [])
        assert "«Привет» — мир!" in result

    def test_long_monologue_splits_into_paragraphs(self):
        # Single speaker (e.g. an upload with no timeline), continuous speech with
        # tiny gaps over ~150s → must break into multiple blocks via the length cap,
        # not collapse into one wall of text.
        segments = [_Seg(float(i) * 3, float(i) * 3 + 2.5, f"s{i}") for i in range(50)]
        result = _build_transcript(segments, [])  # no timeline → all "Участник"
        assert result.count("Участник:") > 1
        # Every segment's text is still present.
        assert "s0" in result and "s49" in result


class TestTranscriptionDiagnostics:
    def test_speaker_attribution_ratio_uses_word_timestamps(self):
        segments = [_Seg(0.0, 4.0, "one two", [
            _Word(0.0, 1.0, "one"),
            _Word(2.0, 4.0, "two"),
        ])]
        ratio = _speaker_attribution_ratio(segments, [(0.0, "Alice"), (1.0, None)])
        assert ratio == pytest.approx(1 / 3, abs=0.0001)

    def test_hints_include_title_participants_and_glossary(self, monkeypatch):
        monkeypatch.setattr(recorder.config, "WHISPER_GLOSSARY", "Sifox, ГПБМ")
        monkeypatch.setattr(recorder.config, "WHISPER_PROMPT_MAX_CHARS", 800)
        prompt, hotwords = _transcription_hints(
            {"title": "ГПБМ статус"}, ["Alice", "Protocaller", "Bob"]
        )
        assert "ГПБМ статус" in prompt
        assert "Alice" in prompt and "Bob" in prompt
        assert "Protocaller" not in prompt
        assert "Sifox" in hotwords


class TestFmtTime:
    def test_seconds_only(self):
        assert _fmt_time(45) == "00:45"

    def test_minutes(self):
        assert _fmt_time(125) == "02:05"

    def test_hours(self):
        assert _fmt_time(3725) == "01:02:05"


class _Proc:
    def __init__(self, returncode=None):
        self.returncode = returncode


class _Capture:
    def __init__(self, parec_returncode=None, ffmpeg_returncode=None):
        self.parec = _Proc(parec_returncode)
        self.ffmpeg = _Proc(ffmpeg_returncode)


class TestConfirmAudioCaptureStarted:
    def test_accepts_observed_file_growth_immediately(self, monkeypatch, tmp_path):
        sizes = AsyncMock(side_effect=[12_000, 12_000, 18_000])
        monkeypatch.setattr(recorder.fsio, "size", sizes)
        monkeypatch.setattr(recorder.asyncio, "sleep", AsyncMock())

        asyncio.run(
            _confirm_audio_capture_started(_Capture(), tmp_path / "audio.wav")
        )

        assert sizes.await_count == 3

    def test_accepts_live_capture_while_monitor_is_silent(self, monkeypatch, tmp_path):
        sizes = AsyncMock(return_value=0)
        monkeypatch.setattr(recorder.fsio, "size", sizes)
        monkeypatch.setattr(recorder.asyncio, "sleep", AsyncMock())

        asyncio.run(
            _confirm_audio_capture_started(_Capture(), tmp_path / "audio.wav")
        )

        assert sizes.await_count > 1

    @pytest.mark.parametrize(
        ("parec_code", "ffmpeg_code"),
        [(1, None), (None, 1)],
    )
    def test_rejects_dead_capture_process(
        self, monkeypatch, tmp_path, parec_code, ffmpeg_code
    ):
        monkeypatch.setattr(recorder.fsio, "size", AsyncMock(return_value=0))

        with pytest.raises(RuntimeError, match="процесс захвата завершился"):
            asyncio.run(
                _confirm_audio_capture_started(
                    _Capture(parec_code, ffmpeg_code), tmp_path / "audio.wav"
                )
            )


class _JoinElement:
    def __init__(self, *, visible=True, hide_on_click=False, attributes=None):
        self.visible = visible
        self.hide_on_click = hide_on_click
        self.attributes = attributes or {}
        self.clicked = False
        self.value = None

    async def is_visible(self, **kwargs):
        return self.visible

    async def click(self, **kwargs):
        self.clicked = True
        if self.hide_on_click:
            self.visible = False

    async def is_enabled(self):
        return True

    async def get_attribute(self, name):
        return self.attributes.get(name)

    async def fill(self, value, **kwargs):
        self.value = value

    async def input_value(self, **kwargs):
        return self.value


class _JoinLocator:
    def __init__(self, elements=()):
        self.elements = list(elements)

    async def count(self):
        return len(self.elements)

    def nth(self, index):
        return self.elements[index]


class _JoinSurface:
    def __init__(self, url, *, selector_elements=None, state=None):
        self.url = url
        self.selector_elements = selector_elements or {}
        self.state = state or {}

    def locator(self, selector):
        return _JoinLocator(self.selector_elements.get(selector, ()))

    async def evaluate(self, script):
        return self.state


class _JoinPage(_JoinSurface):
    def __init__(self, *, frames=(), selector_elements=None, state=None):
        super().__init__(
            "https://telemost.yandex.ru/j/test",
            selector_elements=selector_elements,
            state=state,
        )
        self.frames = list(frames)
        self.wait_for_timeout = AsyncMock()


class TestTelemostThreeJoin:
    @pytest.mark.parametrize("shell", [{}, {"has_leave": True, "has_mic": True}])
    def test_guest_onboarding_is_dismissed_before_form_is_visible(self, shell):
        acknowledgement = _JoinElement(hide_on_click=True)
        shell_button = _JoinElement(hide_on_click=True)
        unrelated = _JoinElement(hide_on_click=True)
        frame = _JoinSurface(
            "https://telemost.yandex.ru/private-join/test",
            selector_elements={
                recorder._GUEST_ACK_SELECTOR: [acknowledgement],
                "button:has-text('Закрыть')": [unrelated],
            },
        )
        page = _JoinPage(
            frames=[frame], state=shell,
            selector_elements={recorder._GUEST_ACK_SELECTOR: [shell_button]},
        )

        async def inspect_frame(_script):
            if acknowledgement.clicked:
                return {"has_join": True, "has_name_input": True}
            return {"labels": ["  \u00a0понятно"]}

        frame.evaluate = inspect_frame
        frame.wait_for_timeout = AsyncMock()
        assert not asyncio.run(_telemost_call_state(page))["has_visible_prejoin"]
        state = asyncio.run(recorder._probe_telemost_admission(page))
        assert acknowledgement.clicked
        assert state["has_visible_prejoin"] and state["has_join"] and state["has_name_input"]
        assert not _is_join_confirmed(state)
        assert not shell_button.clicked and not unrelated.clicked

    def test_guest_onboarding_is_dismissed_without_the_iframe(self):
        """Since 2026-12-24 the form lives in the page itself, in a shadow root."""
        acknowledgement = _JoinElement(hide_on_click=True)
        page = _JoinPage(selector_elements={recorder._GUEST_ACK_SELECTOR: [acknowledgement]})

        async def inspect_page(_script):
            return {"has_join": True, "has_name_input": True} if acknowledgement.clicked else {}

        page.evaluate = inspect_page
        state = asyncio.run(recorder._probe_telemost_admission(page))
        assert acknowledgement.clicked
        assert state["has_visible_prejoin"] and not _is_join_confirmed(state)

    def test_every_call_probe_sees_shadow_roots_and_skips_the_sidebar_widget(self):
        """A bare document.querySelectorAll finds nothing in Telemost's shadow root."""
        scripts = []
        page = _JoinPage()

        async def capture(script):
            scripts.append(script)
            return [] if "rootStroke" in script else {}

        page.evaluate = capture
        asyncio.run(recorder._telemost_surface_state(page))
        asyncio.run(recorder._participant_snapshot(page))
        asyncio.run(recorder._active_speaker_snapshot(page))
        assert len(scripts) == 3
        for script in scripts:
            assert "shadowRoot" in script and "yamb-call-widget" in script
            assert "document.querySelectorAll" not in script

    def test_stacked_guest_onboarding_is_closed_from_the_top(self):
        top = _JoinElement(hide_on_click=True)
        covered = _JoinElement(hide_on_click=True)
        click = covered.click

        async def click_when_uncovered(**kwargs):
            if not top.clicked:
                raise TimeoutError("another dialog intercepts pointer events")
            await click(**kwargs)

        covered.click = click_when_uncovered
        frame = _JoinSurface(
            "https://telemost.yandex.ru/private-join/test",
            selector_elements={recorder._GUEST_ACK_SELECTOR: [covered, top]},
        )
        frame.wait_for_timeout = AsyncMock()
        asyncio.run(recorder._dismiss_guest_acks(frame))
        assert top.clicked and covered.clicked

    @pytest.mark.parametrize("state", [
        {"has_waiting_room": True}, {"ended": True}, {"has_leave": True},
        {"has_join": True, "has_name_input": True},
    ])
    def test_pre_form_acknowledgement_does_not_touch_other_admission_states(self, state):
        acknowledgement = _JoinElement()
        frame = _JoinSurface(
            "https://telemost.yandex.ru/private-join/test",
            selector_elements={recorder._GUEST_ACK_SELECTOR: [acknowledgement]},
            state=state,
        )
        asyncio.run(recorder._probe_telemost_admission(_JoinPage(frames=[frame])))
        assert not acknowledgement.clicked

    def test_media_dismissal_does_not_click_browser_launcher_during_join(self):
        launcher = _JoinElement()
        page = _JoinPage(selector_elements={"button:has-text('Продолжить')": [launcher]})
        asyncio.run(recorder._dismiss_media_modals(page, exclude_browser_launcher=True))
        assert not launcher.clicked

    def test_uses_explicit_browser_control_without_forcing_click(self):
        page = _JoinPage()
        control = _JoinElement()
        control.click = AsyncMock()

        def role(role, *, name):
            assert role == "button"
            assert name.fullmatch("Продолжить в браузере")
            assert name.fullmatch("Continue in browser")
            assert not name.fullmatch("Открыть в приложении")
            return _JoinLocator([_JoinElement(visible=False), control])

        page.get_by_role = role
        assert asyncio.run(recorder._continue_telemost_in_browser(page))
        control.click.assert_awaited_once_with(timeout=3_000)

    def test_native_handoff_is_reported_separately_from_waiting_room(self):
        failure = recorder._telemost_admission_failure
        assert "переход в приложение" in failure({}, True)
        assert "переход в приложение" not in failure({"has_visible_prejoin": True}, True)
        assert "организатор" in failure({"has_waiting_room": True}, True).lower()

    def test_handoff_waits_after_native_app_attempt_and_retries_once(self, monkeypatch):
        page = _JoinPage()
        handoff = recorder._TelemostBrowserHandoff(0)
        click = AsyncMock(return_value=True)
        monkeypatch.setattr(recorder, "_continue_telemost_in_browser", click)
        handoff.observe({"url": "telemost://example"}, 5)
        ready = handoff.next_click_at
        asyncio.run(handoff.step(page, {}, 10))
        click.assert_not_awaited()
        asyncio.run(handoff.step(page, {"has_visible_prejoin": True}, ready))
        click.assert_not_awaited()
        asyncio.run(handoff.step(page, {"has_waiting_room": True}, ready))
        click.assert_not_awaited()
        asyncio.run(handoff.step(page, {}, ready))
        click.assert_awaited_once_with(page)
        deadline = handoff.next_click_at
        asyncio.run(handoff.step(page, {}, deadline - 1))
        click.assert_awaited_once()
        asyncio.run(handoff.step(page, {}, deadline))
        asyncio.run(handoff.step(page, {}, handoff.next_click_at))
        assert click.await_count == 2

    @pytest.mark.parametrize("use_iframe", [False, True])
    def test_guest_name_enables_join_after_validation(self, use_iframe):
        name = _JoinElement()
        join = _JoinElement()
        unrelated_text = _JoinElement()
        validated = False
        options = []

        async def enabled():
            return name.value == "Protocaller" and validated

        async def click(**kwargs):
            assert await enabled()
            options.append(kwargs)

        join.is_enabled = enabled
        join.click = click
        form = {"input[name='name']": [name],
                "button[data-testid='enter-conference-button']": [join]}
        if use_iframe:
            page = _JoinPage(
                frames=[_JoinSurface("https://telemost.yandex.ru/private-join/test",
                                     selector_elements=form)],
                selector_elements={"input[type='text']": [unrelated_text]},
            )
        else:
            page = _JoinPage(selector_elements=form)

        assert asyncio.run(_click_visible_join_button(page)) is None
        assert name.value == "Protocaller"
        assert unrelated_text.value is None
        assert not options
        validated = True
        name.fill = AsyncMock(side_effect=AssertionError("must not reset validation"))
        assert asyncio.run(_click_visible_join_button(page, retry=True))
        name.fill.assert_not_awaited()
        assert options == [{"timeout": 5_000}]

    @pytest.mark.parametrize("retry", [False, True])
    def test_late_guest_form_gets_name_before_join(self, retry):
        page = _JoinPage()
        # Initial page setup can finish before Telemost mounts its iframe.
        assert asyncio.run(_fill_guest_name(page)) is None

        name = _JoinElement()
        name.value = "Гость"
        join = _JoinElement()
        names_at_click = []

        async def click(**kwargs):
            names_at_click.append(name.value)

        join.click = click
        page.frames.append(_JoinSurface(
            "https://telemost.yandex.ru/private-join/test",
            selector_elements={
                "input[type='text']": [name],
                "button[data-testid='enter-conference-button']": [join],
            },
        ))

        clicked_via = asyncio.run(_click_visible_join_button(page, retry=retry))

        assert clicked_via.startswith("private-join iframe")
        assert names_at_click == ["Protocaller"]

    def test_fills_name_and_clicks_join_inside_private_join_iframe(self):
        name = _JoinElement()
        join = _JoinElement()
        frame = _JoinSurface(
            "https://telemost.yandex.ru/private-join/test",
            selector_elements={
                "input[type='text']": [name],
                "button:has-text('Подключиться')": [join],
            },
        )
        page = _JoinPage(frames=[frame])

        filled_via = asyncio.run(_fill_guest_name(page))
        clicked_via = asyncio.run(_click_visible_join_button(page))

        assert filled_via.startswith("private-join iframe")
        assert clicked_via.startswith("private-join iframe")
        assert name.value == "Protocaller"
        assert join.clicked

    def test_dismisses_new_onboarding_overlay(self):
        button = _JoinElement(hide_on_click=True)
        page = _JoinPage(
            selector_elements={"button:has-text('Звучит отлично')": [button]}
        )

        dismissed = asyncio.run(_dismiss_join_overlays(page))

        assert dismissed
        assert button.clicked

    def test_dismisses_entire_chain_of_join_overlays(self):
        welcome = _JoinElement(hide_on_click=True)
        understood_first = _JoinElement(hide_on_click=True)
        understood_second = _JoinElement(hide_on_click=True)
        page = _JoinPage(
            selector_elements={
                "button:has-text('Звучит отлично')": [welcome],
                "button:has-text('Понятно')": [
                    understood_first,
                    understood_second,
                ],
            }
        )

        dismissed = asyncio.run(_dismiss_join_overlays(page))

        assert dismissed
        assert welcome.clicked
        assert understood_first.clicked
        assert understood_second.clicked

    def test_turns_off_explicitly_enabled_prejoin_camera(self):
        camera = _JoinElement(
            attributes={"aria-label": "Выключить камеру"},
        )
        frame = _JoinSurface(
            "https://telemost.yandex.ru/private-join/test",
            selector_elements={"button,[role='button']": [camera]},
        )
        page = _JoinPage(frames=[frame])

        changed = asyncio.run(_ensure_prejoin_camera_off(page))

        assert changed
        assert camera.clicked

    def test_does_not_enable_already_disabled_prejoin_camera(self):
        camera = _JoinElement(
            attributes={"aria-label": "Включить камеру"},
        )
        frame = _JoinSurface(
            "https://telemost.yandex.ru/private-join/test",
            selector_elements={"button,[role='button']": [camera]},
        )
        page = _JoinPage(frames=[frame])

        changed = asyncio.run(_ensure_prejoin_camera_off(page))

        assert not changed
        assert not camera.clicked

    def test_prejoin_iframe_wins_over_background_end_call_control(self):
        frame = _JoinSurface(
            "https://telemost.yandex.ru/private-join/test",
            state={
                "has_leave": False,
                "has_mic": True,
                "has_join": True,
                "has_name_input": True,
                "has_waiting_room": False,
                "in_call_signal_count": 0,
                "labels": ["подключиться"],
            },
        )
        page = _JoinPage(
            frames=[frame],
            state={
                "has_leave": True,
                "has_mic": True,
                "has_join": False,
                "has_name_input": False,
                "has_waiting_room": False,
                "in_call_signal_count": 0,
                "labels": ["завершить звонок"],
            },
        )

        state = asyncio.run(_telemost_call_state(page))

        assert state["has_leave"]
        assert state["has_visible_prejoin"]
        assert not _is_join_confirmed(state)

    def test_new_call_shell_is_confirmed_after_prejoin_iframe_disappears(self):
        page = _JoinPage(
            state={
                "has_leave": True,
                "has_mic": True,
                "has_join": False,
                "has_name_input": False,
                "has_waiting_room": False,
                "in_call_signal_count": 0,
                "labels": ["завершить звонок"],
            }
        )

        state = asyncio.run(_telemost_call_state(page))

        assert not state["has_visible_prejoin"]
        assert _is_join_confirmed(state)

    def test_e2e_speaker_uses_same_private_join_iframe(self):
        join = _JoinElement()
        frame = _JoinSurface(
            "https://telemost.yandex.ru/private-join/test",
            selector_elements={"button:has-text('Подключиться')": [join]},
        )
        page = _JoinPage(frames=[frame])

        surface, _, selector, found = asyncio.run(
            _wait_for_join_control(
                page,
                ("button:has-text('Подключиться')",),
                timeout_ms=100,
            )
        )

        assert surface == "private-join iframe"
        assert selector == "button:has-text('Подключиться')"
        assert found is join


class _PulseModuleProc:
    def __init__(self, returncode, stdout=b"", stderr=b""):
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self):
        return self._stdout, self._stderr


class TestCreatePulseSink:
    def test_returns_module_id(self, monkeypatch):
        create = AsyncMock(return_value=_PulseModuleProc(0, b"42\n"))
        monkeypatch.setattr(recorder.asyncio, "create_subprocess_exec", create)

        assert asyncio.run(_create_pulse_sink("meet_test")) == 42

    def test_surfaces_pactl_failure(self, monkeypatch):
        create = AsyncMock(
            return_value=_PulseModuleProc(1, stderr=b"Connection refused")
        )
        monkeypatch.setattr(recorder.asyncio, "create_subprocess_exec", create)

        with pytest.raises(RuntimeError, match="Connection refused"):
            asyncio.run(_create_pulse_sink("meet_test"))


def test_claim_uses_joining_until_capture_is_confirmed():
    source = (Path(__file__).parent.parent / "database" / "models.py").read_text(
        encoding="utf-8"
    )
    claim = source.split("async def claim_meeting_for_recording", 1)[1].split(
        "async def mark_duplicate_if_sibling_active", 1
    )[0]

    assert "SET status = 'joining'" in claim
    assert "o.status IN ('joining', 'recording')" in claim
