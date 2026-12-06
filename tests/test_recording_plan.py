from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from canedge_uploader.config import Settings
from canedge_uploader.metadata import build_metadata, load_metadata, save_metadata
from canedge_uploader.pipeline import CancelledError, Processor
from canedge_uploader.segmentation import (
    Selection, SpeedSettings, TimeRange, assign_metadata, speed_samples, suggest_ranges, validate_ranges,
)

try:
    import numpy as np
    from asammdf import MDF, Signal
except ImportError:
    MDF = None


SHARED = {"driver": "Alex", "track": "Lot", "purpose": "Shakedown",
          "session_id": "TEST_SHARED", "session_date": "2026-12-06",
          "extensions": {"vehicle": {"damper_clicks": [1, 2]}}}


class RangeTests(unittest.TestCase):
    def test_grouped_values_can_be_overridden_independently(self):
        first, second = assign_metadata(SHARED, 2)
        first["driver"] = "Sam"
        first["extensions"]["vehicle"]["damper_clicks"].append(3)
        self.assertEqual(second, SHARED)
        a = build_metadata("first.mf4", **first)
        b = build_metadata("second.mf4", **second)
        self.assertEqual(a["session_id"], b["session_id"])
        self.assertNotEqual(a["recording_id"], b["recording_id"])
        self.assertNotEqual(a["session"]["driver"], b["session"]["driver"])

    def test_validation_rejects_invalid_bounds_and_sorts_valid_bounds(self):
        for invalid in (TimeRange(-1, 2), TimeRange(2, 1), TimeRange(2, 2),
                        TimeRange(1, 11), TimeRange(float("nan"), 2)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_ranges([invalid], 10)
        with self.assertRaises(ValueError):
            validate_ranges([TimeRange(0, 5), TimeRange(4, 9)], 10)
        self.assertEqual(validate_ranges([TimeRange(5, 9), TimeRange(0, 5)], 10),
                         [TimeRange(0, 5), TimeRange(5, 9)])

    def test_sustained_stationary_period_separates_buffered_runs(self):
        time = list(range(91))
        speed = [4 if 8 <= t <= 16 or 52 <= t <= 63 else 0 for t in time]
        self.assertEqual(suggest_ranges(time, speed, 90), [
            TimeRange(3, 21, "speed_threshold"), TimeRange(47, 68, "speed_threshold"),
        ])

    def test_empty_invalid_short_and_stationary_data(self):
        self.assertEqual(suggest_ranges([], [], 0), [])
        self.assertEqual(suggest_ranges([0, 1, 2], [float("inf"), None, "invalid"], 2), [])
        self.assertEqual(suggest_ranges(range(20), [0] * 20, 19), [])
        self.assertEqual(suggest_ranges(range(5), [7] * 5, 4), [])

    def test_gaps_do_not_count_as_stops_or_extend_buffers(self):
        time = list(range(7)) + [7.3, 9.1, 10] + list(range(40, 47))
        speeds = [6] * 7 + [float("nan"), 0, 0] + [6] * 7
        self.assertEqual(suggest_ranges(time, speeds, 46), [
            TimeRange(0, 6, "speed_threshold"), TimeRange(40, 46, "speed_threshold"),
        ])

    def test_configurable_threshold_and_overlapping_buffers(self):
        time = list(range(31))
        speed = [15 if 5 <= t <= 10 or 17 <= t <= 24 else 0 for t in time]
        settings = SpeedSettings(10, 4, 5, 20, 20)
        self.assertEqual(suggest_ranges(time, speed, 30, settings), [
            TimeRange(0, 13.5, "speed_threshold"), TimeRange(13.5, 30, "speed_threshold"),
        ])

    def test_missing_and_ambiguous_speed_channels(self):
        self.assertIsNone(speed_samples(SimpleNamespace(whereis=lambda _: [])))
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            speed_samples(SimpleNamespace(whereis=lambda _: [(0, 1), (1, 1)]))

    def test_original_sidecar_api_still_works(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.mf4"
            record = build_metadata(path, **SHARED)
            self.assertEqual(load_metadata(save_metadata(record, path)), record)


class MockDestination:
    root_url = "https://example.invalid/library"

    def __init__(self):
        self.state = {}
        self.objects = {}
        self.fail_raw_json = True

    def prepare(self):
        pass

    def read_upload_state(self):
        return deepcopy(self.state)

    def write_upload_state(self, state):
        self.state = deepcopy(state)

    def list_date_folders(self):
        return sorted({day for day, _, _ in self.objects}, reverse=True)

    def raw_items_in_date(self, day):
        return [{"name": name} for name in self.names_in_date(day, "Raw") if name.endswith(".mf4")]

    def names_in_date(self, calendar_date, subfolder=None):
        return {name for day, folder, name in self.objects if (day, folder) == (calendar_date, subfolder)}

    def upload_file(self, path, day, progress, overwrite=False, subfolder=None, upload_name=None):
        name = upload_name or path.name
        if self.fail_raw_json and subfolder == "Raw" and name.endswith(".json"):
            raise OSError("Simulated sidecar upload failure")
        key = day, subfolder, name
        if key in self.objects and not overwrite:
            raise AssertionError("Duplicate upload")
        self.objects[key] = load_metadata(path) if path.suffix == ".json" else path.read_bytes()
        return {"webUrl": f"https://example.invalid/{name}"}

    def read_recording_sidecar(self, day, name, subfolder=None):
        return self.objects[day, subfolder, name]


@unittest.skipUnless(MDF is not None, "Install the uploader's asammdf dependency")
class RecordingTests(unittest.TestCase):
    @staticmethod
    def write_mf4(path, *channels):
        path.parent.mkdir(parents=True, exist_ok=True)
        timestamps = np.arange(81, dtype=float)
        with MDF(version="4.10") as mdf:
            mdf.header.start_time = datetime(2026, 12, 6, 20, tzinfo=timezone.utc)
            for channel, samples in channels:
                mdf.append([Signal(samples, timestamps, name=channel)])
            mdf.save(str(path), overwrite=True)

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        dbcs = self.root / "dbc"
        dbcs.mkdir()
        (dbcs / "BMS.dbc").write_text("", encoding="utf-8")
        (dbcs / "VCU.dbc").write_text("", encoding="utf-8")
        self.settings = Settings("", "", "", "", "", dbcs)
        self.speed = np.where(((np.arange(81) >= 5) & (np.arange(81) <= 12)) |
                              ((np.arange(81) >= 55) & (np.arange(81) <= 64)), 7.0, 0.0)

    def fixture(self, relative):
        path = self.root / relative
        self.write_mf4(path, ("VCU_Speed_MPH", self.speed), ("BMS_Current", np.arange(81, dtype=float)))
        return path

    def test_segments_and_unsegmented_duplicates_have_matched_distinct_sidecars(self):
        first = self.fixture("a/00000001.MF4")
        second = self.fixture("b/00000001.MF4")
        original = first.read_bytes()
        selected = [Selection(dict(SHARED, driver="A"), TimeRange(3, 17)),
                    Selection(dict(SHARED, driver="B"), TimeRange(51, 69))]
        output = self.root / "output"
        plan = {first: selected, second: [Selection(dict(SHARED, driver="C"))]}
        with patch.object(Processor, "_decode", side_effect=lambda raw, source, dbcs: MDF(str(source))):
            report = Processor(self.settings, recording_plan=plan).decode_local([first, second], output)
            rerun = Processor(self.settings, recording_plan=plan).decode_local([first, second], output)
        self.assertEqual((report.saved, report.failed, rerun.skipped), (3, 0, 3))
        self.assertEqual(first.read_bytes(), original)
        mf4s, sidecars = sorted(output.glob("*.mf4")), sorted(output.glob("*.json"))
        self.assertEqual([path.stem for path in mf4s], [path.stem for path in sidecars])
        by_driver = {data["session"]["driver"]: data for data in map(load_metadata, sidecars)}
        self.assertEqual(set(by_driver), {"A", "B", "C"})
        self.assertEqual({data["session_id"] for data in by_driver.values()}, {"TEST_SHARED"})
        self.assertEqual(len({data["recording_id"] for data in by_driver.values()}), 3)
        self.assertEqual(by_driver["A"]["source"]["original_recording_id"],
                         by_driver["B"]["source"]["original_recording_id"])
        self.assertNotEqual(by_driver["A"]["source"]["original_recording_id"],
                            by_driver["C"]["source"]["original_recording_id"])
        self.assertEqual(by_driver["A"]["source"]["duration_seconds"], 14)
        segment = next(path for path in mf4s if "_seg001-" in path.name)
        with MDF(str(segment)) as mf4:
            current = mf4.get("BMS_Current")
            self.assertEqual(current.samples[0], 3)
            self.assertEqual(current.timestamps[0], 0)
            self.assertTrue(np.all(current.timestamps <= 14))

    def test_fallback_decoding_is_cached_and_passes_both_bundled_dbc_types(self):
        raw = self.root / "raw.mf4"
        self.write_mf4(raw, ("Raw_Sample", self.speed))
        decoded = self.fixture("decoded.mf4")
        seen = []

        def decode(_raw, kwargs):
            seen.extend(Path(path).name for path, _ in kwargs["database_files"]["CAN"])
            return MDF(str(decoded))

        cache = {}
        processor = Processor(self.settings, decoded_cache=cache,
                              recording_plan={raw: [Selection(deepcopy(SHARED))]})
        with patch.object(MDF, "extract_bus_logging", autospec=True,
                          side_effect=lambda instance, **kwargs: decode(instance, kwargs)) as extract:
            suggestions = processor.suggest_segments(raw, 80, SpeedSettings(), self.root)
            result = processor.decode_local([raw], self.root / "output")
        self.assertEqual(len(suggestions), 2)
        self.assertEqual(seen, ["BMS.dbc", "VCU.dbc"])
        self.assertEqual(extract.call_count, 1)
        self.assertEqual((result.saved, result.failed), (1, 0))

    def test_fast_upload_preview_does_not_open_mf4(self):
        self.fixture("LOG/9B3425A8/00000001/00000001.MF4")
        with patch("asammdf.MDF", side_effect=AssertionError("Unexpected open")):
            preview = Processor(self.settings, MockDestination()).preview_upload_from_sd(self.root)
        self.assertEqual(preview.upload_count, 1)

    def test_partial_upload_retries_without_losing_state_or_duplicating_objects(self):
        source = self.fixture("LOG/9B3425A8/00000001/00000001.MF4")
        destination = MockDestination()
        plan = {source: [Selection(deepcopy(SHARED), TimeRange(3, 17))]}
        with patch.object(Processor, "_decode", side_effect=lambda raw, source, dbcs: MDF(str(source))):
            first = Processor(self.settings, destination, recording_plan=plan).upload_from_sd(self.root)
            self.assertEqual((first.uploaded, first.failed, destination.state), (0, 1, {}))
            destination.fail_raw_json = False
            second = Processor(self.settings, destination, recording_plan=plan).upload_from_sd(self.root)
        self.assertEqual((second.uploaded, second.failed, len(destination.objects)), (1, 0, 4))
        self.assertEqual(destination.state["devices"]["9B3425A8"]["session"], 1)

    def test_invalid_plan_and_cancellation_leave_input_untouched(self):
        source = self.fixture("local/test.mf4")
        original = source.read_bytes()
        output = self.root / "output"
        with self.assertRaisesRegex(ValueError, "assign metadata"):
            Processor(self.settings, recording_plan={source: [Selection(None)]}).decode_local([source], output)
        cancel = Event()
        cancel.set()
        with self.assertRaises(CancelledError):
            Processor(self.settings, cancel=cancel, recording_plan={
                source: [Selection(deepcopy(SHARED))]
            }).decode_local([source], output)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(list(output.iterdir()), [])


if __name__ == "__main__":
    unittest.main()