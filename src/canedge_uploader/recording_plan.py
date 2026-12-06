"""Process a reviewed set of recording selections using the uploader's I/O."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from . import rules
from .files import discover_dbcs, sha256_file
from .metadata import build_metadata, load_metadata, save_metadata, validate_metadata
from .models import ArtifactPlan, RecordingContext, RunSummary, Segment
from .naming import make_artifact_plans
from .segmentation import Selection, SpeedSettings, TimeRange, cut_mdf, file_signature, save_cut
from .segmentation import shifted_start, speed_samples, suggest_ranges, validate_ranges


MANAGED_RAW_RE = re.compile(r"_rec-[0-9a-f]{20}(?:_seg\d+-[0-9a-f]{20})?_RAW\.mf4$", re.IGNORECASE)


@dataclass(frozen=True)
class StagedPair:
    mf4: Path
    json: Path
    plan: ArtifactPlan
    raw: bool = False


class PlannedProcessing:
    """Reviewed-plan workflows backed by the existing Processor."""

    def _cache_key(self, source: Path, dbcs: list[Path]) -> tuple:
        return (file_signature(source), self.settings.decode_can_bus,
                tuple((dbc, file_signature(dbc)) for dbc in dbcs))

    def _open_decoded(self, raw, source: Path, dbcs: list[Path]):
        from asammdf import MDF

        cached = self.decoded_cache.get(source)
        if cached and cached[1].is_file() and cached[0] == self._cache_key(source, dbcs):
            return MDF(str(cached[1]))
        self._emit("decode", f"Decoding {source}", file=source)
        return self._decode(raw, source, dbcs)

    def suggest_segments(self, source: Path, duration: float, options: SpeedSettings, cache_dir: Path):
        from asammdf import MDF

        with MDF(str(source)) as raw:
            self._check_cancel()
            samples = speed_samples(raw)
            if samples is None:
                dbcs = discover_dbcs(self.settings.dbc_dir)
                key = self._cache_key(source, dbcs)
                with self._open_decoded(raw, source, dbcs) as decoded:
                    samples = speed_samples(decoded)
                    if self._has_samples(decoded) and self.decoded_cache.get(source, (None,))[0] != key:
                        self._check_cancel()
                        with tempfile.TemporaryDirectory(dir=cache_dir, prefix="preview-") as stage:
                            target = Path(stage) / "decoded.mf4"
                            decoded.save(str(target), overwrite=True)
                            cached = cache_dir / (sha256(os.fsencode(source)).hexdigest() + ".mf4")
                            target.replace(cached)
                        self.decoded_cache[source] = (key, cached)
            if samples is None:
                raise ValueError("VCU_Speed_MPH was not found in the raw or decoded recording.")
            result = suggest_ranges(*samples, duration, options)
            self._check_cancel()
            return result

    def _validate_plan(self, files: list[Path]) -> None:
        if self.recording_plan is None:
            return
        if {path.resolve() for path in files} != self.recording_plan.keys():
            raise ValueError("The discovered recordings changed. Review the recording list again.")
        for source, selections in self.recording_plan.items():
            if not selections or (any(item.bounds is None for item in selections) and len(selections) != 1):
                raise ValueError(f"{source}: choose either the original or one or more segments")
            for selection in selections:
                if selection.metadata is None:
                    raise ValueError(f"{source}: assign metadata before processing")
                build_metadata("validation.mf4", **selection.metadata, provenance={
                    "original_file": source.name, "original_recording_id": "validation",
                    "start_seconds": 0, "end_seconds": 0, "duration_seconds": 0,
                    "segment_index": None, "segmentation_method": "none",
                })

    @staticmethod
    def _has_samples(mdf) -> bool:
        return any(group.channel_group.cycles_nr for group in mdf.groups)

    def _process_planned(self, source: Path, source_root: Path, dbcs: list[Path],
                         work_dir: Path, summary: RunSummary, upload: bool) -> str:
        from asammdf import MDF
        from .pipeline import clean_can_source_names

        selections = self.recording_plan[source.resolve()]
        with ExitStack() as stack:
            stage = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=work_dir, prefix="recording-")))
            raw = stack.enter_context(MDF(str(source)))
            if not self._has_samples(raw):
                raise ValueError("The source MF4 contains no telemetry samples")
            context = self._context_from_mdf(raw, source, source_root)
            ordered = validate_ranges((item.bounds for item in selections if item.bounds), context.duration_seconds)
            by_bounds = {item.bounds: item for item in selections}
            locator = source.relative_to(source_root).as_posix().casefold() if upload else os.path.normcase(str(source.resolve()))
            original_id = sha256((locator + ":" + sha256_file(source)).encode("utf-8")).hexdigest()
            self._check_cancel()
            decoded = stack.enter_context(self._open_decoded(raw, source, dbcs))
            clean_can_source_names(decoded)
            decoded.header.start_time = context.start_time
            summary.decoded += 1
            pairs = []
            for index, bounds in enumerate(ordered or [None], 1):
                self._check_cancel()
                label = f"segment {index}: {bounds.start:g}–{bounds.end:g} s" if bounds else "original"
                self._emit("segment", f"{source} — {label}", file=source)
                pairs.extend(self._stage_selection(stage, raw, decoded, context, by_bounds[bounds],
                                                   index, original_id, upload))
            urls = []
            for pair in pairs:
                self._check_cancel()
                if upload:
                    url = self._publish_remote(pair, source, summary)
                    if url is not None:
                        urls.append(url)
                else:
                    self._publish_local(pair, work_dir, summary)
            summary.uploaded += len(urls)
            summary.uploaded_urls.extend(url for url in urls if url)
            return next((pair.plan.filename for pair in reversed(pairs) if pair.raw), "")

    def _stage_selection(self, stage, raw, decoded, context: RecordingContext, selection: Selection,
                         index: int, original_id: str, upload: bool) -> list[StagedPair]:
        bounds = selection.bounds
        offset = bounds.start if bounds else 0.0
        end = bounds.end if bounds else context.duration_seconds
        duration = end - offset
        selected_context = replace(context, start_time=shifted_start(context.start_time, offset),
                                   duration_seconds=duration)
        identity = f"_rec-{original_id[:20]}"
        if bounds:
            encoded = f"{float(bounds.start).hex()}:{float(bounds.end).hex()}".encode("ascii")
            identity += f"_seg{index:03d}-{sha256(encoded).hexdigest()[:20]}"
        pairs = []
        with ExitStack() as stack:
            signal_mdf = stack.enter_context(cut_mdf(decoded, bounds)) if bounds and self._has_samples(decoded) else decoded
            segments = rules.build_segments(signal_mdf if rules.requires_decoded_data() else None, selected_context)
            for plan in make_artifact_plans(selected_context, segments):
                self._check_cancel()
                start = plan.segment.start or 0.0
                stop = duration if plan.segment.stop is None else plan.segment.stop
                cut_required = bool(bounds) or plan.segment.start is not None or plan.segment.stop is not None
                actual = TimeRange(offset + start, min(end, offset + stop))
                if cut_required:
                    validate_ranges([TimeRange(start, stop)], duration)
                provenance = {
                    "original_file": context.source_path.name,
                    "original_recording_id": original_id,
                    "segment_index": index if bounds else None,
                    "start_seconds": actual.start, "end_seconds": actual.end,
                    "duration_seconds": actual.end - actual.start,
                    "segmentation_method": bounds.method if bounds else ("rule" if cut_required else "none"),
                }
                start_time = shifted_start(context.start_time, actual.start)
                name = Path(plan.filename).stem + identity + ".mf4"
                plan = replace(plan, filename=name, calendar_date=start_time.date().isoformat(),
                               start_time=start_time, segment=Segment())
                with ExitStack() as artifact:
                    if bounds and start == 0 and stop == duration:
                        clipped = signal_mdf
                    elif cut_required and self._has_samples(decoded):
                        clipped = artifact.enter_context(cut_mdf(decoded, actual))
                    else:
                        clipped = decoded
                    target = stage / name
                    if target.exists():
                        raise FileExistsError(target)
                    if self._has_samples(clipped):
                        self._save_decoded_artifact(clipped, plan, target, context.source_path)
                    else:
                        self._emit("decode", f"No decoded samples for {name}; retaining raw channels", file=context.source_path)
                        self._stage_raw(raw, target, context.source_path, actual if cut_required else None, start_time)
                pairs.append(self._stage_pair(target, plan, context, selection, provenance))
                if upload:
                    raw_plan = replace(plan, filename=Path(name).stem + "_RAW.mf4")
                    target = stage / raw_plan.filename
                    self._stage_raw(raw, target, context.source_path, actual if cut_required else None, start_time)
                    pairs.append(self._stage_pair(target, raw_plan, context, selection, provenance, raw=True))
        return pairs

    @staticmethod
    def _stage_raw(raw, target, source, bounds, start_time) -> None:
        if bounds:
            save_cut(raw, bounds, target, start_time)
        else:
            with target.open("xb") as output, source.open("rb") as input_file:
                shutil.copyfileobj(input_file, output)

    @staticmethod
    def _stage_pair(target, plan, context, selection, provenance, *, raw=False) -> StagedPair:
        metadata = build_metadata(
            target, **selection.metadata, start_time=plan.start_time, device_id=context.device_id,
            duration_seconds=provenance["duration_seconds"], provenance=provenance,
        )
        return StagedPair(target, save_metadata(metadata, target), plan, raw)

    def _publish_local(self, pair: StagedPair, output: Path, summary: RunSummary) -> None:
        target_json = output / pair.json.name
        if target_json.exists():
            self._check_existing_sidecar(load_metadata(target_json), pair.json)
        created = []
        replaced = False
        try:
            for src in (pair.mf4, pair.json):
                self._check_cancel()
                target = output / src.name
                if target.exists():
                    if src == pair.json and self.metadata_overwrite:
                        src.replace(target)
                        replaced = True
                    continue
                with target.open("xb") as handle:
                    created.append(target)
                    with src.open("rb") as data:
                        shutil.copyfileobj(data, handle)
        except Exception:
            for target in reversed(created):
                target.unlink()
            raise
        if created or replaced:
            summary.saved += 1
        else:
            summary.skipped += 1
        self._emit("saved", f"Local pair ready: {output / pair.mf4.name}", file=output / pair.mf4.name)

    def _check_existing_sidecar(self, old: dict, new_path: Path) -> None:
        validate_metadata(old)
        fresh = load_metadata(new_path)
        old_source = old.get("source", {})
        if not isinstance(old_source, dict) or (
            old_source.get("original_recording_id") != fresh["source"]["original_recording_id"]
        ):
            raise FileExistsError(f"Unrelated metadata exists: {new_path.name}")
        existing = {key: value for key, value in old.items() if key != "created_at"}
        proposed = {key: value for key, value in fresh.items() if key != "created_at"}
        if existing != proposed and not self.metadata_overwrite:
            raise FileExistsError(
                f"Metadata differs for {new_path.name}. Restore the previous values or enable Replace existing JSON metadata."
            )

    def _publish_remote(self, pair: StagedPair, source: Path, summary: RunSummary) -> str | None:
        day = pair.plan.calendar_date
        names = self._raw_remote_names(day) if pair.raw else self._remote_names(day)
        folder = "Raw" if pair.raw else None
        if pair.json.name in names:
            self._check_existing_sidecar(self.destination.read_recording_sidecar(day, pair.json.name, folder), pair.json)
        url = None
        for path in (pair.mf4, pair.json):
            self._check_cancel()
            overwrite = path == pair.json and self.metadata_overwrite
            if path.name in names and not overwrite:
                continue
            self._emit("upload", f"Uploading {folder + '/' if folder else ''}{path.name}", file=source)
            response = self.destination.upload_file(
                path, day, self._upload_progress(source, path.name),
                overwrite=overwrite, subfolder=folder,
            )
            if path == pair.mf4 or url is None:
                url = str(response.get("webUrl", ""))
            names.add(path.name)
        if url is None:
            summary.skipped += 1
        return url

    def _redecode_managed(self, source: Path, day: str, work_dir: Path, dbcs, summary) -> None:
        from asammdf import MDF
        from .pipeline import clean_can_source_names

        name = source.name[:-len("_RAW.mf4")] + ".mf4"
        output = work_dir / name
        with MDF(str(source)) as raw, self._decode(raw, source, dbcs) as decoded:
            context = self._context_from_mdf(raw, source, work_dir)
            plan = ArtifactPlan(Segment(), name, day, context.start_time)
            if self._has_samples(decoded):
                clean_can_source_names(decoded)
                self._save_decoded_artifact(decoded, plan, output, source)
            else:
                shutil.copyfile(source, output)
            self._upload_decoded(output, plan, summary, True, source)
            summary.decoded += 1