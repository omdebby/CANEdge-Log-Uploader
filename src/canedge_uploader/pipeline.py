from __future__ import annotations

import logging
from copy import deepcopy
import os
import math
import re
import tempfile
from contextlib import nullcontext
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from threading import Event
from typing import Any, Callable
from zoneinfo import ZoneInfo

from . import rules
from .config import Settings
from .files import discover_dbcs, discover_canedge_logs, eastern_time, infer_device_id, mf4_inputs, sha256_file, CANEDGE_DEVICE_RE
from .metadata import build_metadata, save_metadata, sidecar_path, new_session_id
from .models import (
    ArtifactPlan,
    CloudDay,
    ProgressCallback,
    ProgressEvent,
    RecordingContext,
    RunSummary,
    UploadPreview,
    UploadPreviewItem,
)
from .naming import make_artifact_plans, make_raw_artifact_plan
from .segmentation import RecordingInfo, Selection, file_signature
from .recording_plan import PlannedProcessing, MANAGED_RAW_RE

log = logging.getLogger(__name__)

CAN_MESSAGE_COMMENT_RE = re.compile(r"<TX>.*? - ([^<]+)</TX>", re.DOTALL)

RAW_UPLOAD_FILENAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_.+_RAW\.mf4$", re.IGNORECASE)
RAW_UPLOAD_TIMESTAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})_")
UPLOAD_STATE_VERSION = 1


class CancelledError(RuntimeError):
    pass


def clean_can_source_names(mdf: Any) -> None:
    """Use DBC message names for decoded CAN source labels."""
    for group in getattr(mdf, "groups", []):
        for channel in getattr(group, "channels", []):
            source = getattr(channel, "source", None)
            if source is None:
                continue

            match = CAN_MESSAGE_COMMENT_RE.search(getattr(source, "comment", "") or "")
            if not match:
                continue

            message_name = match.group(1).strip()
            if not message_name:
                continue

            source.name = message_name
            source.path = message_name


class Processor(PlannedProcessing):
    def __init__(
        self,
        settings: Settings,
        destination: Any | None = None,
        progress: ProgressCallback | None = None,
        cancel: Event | None = None,
        metadata_values: dict[str, Any] | None = None,
        metadata_overwrite: bool = False,
        recording_plan: dict[Path, list[Selection]] | None = None,
        decoded_cache: dict | None = None,
    ):
        self.settings = settings
        self.destination = destination
        self.progress = progress or (lambda event: None)
        self.cancel = cancel or Event()
        self._remote_name_cache: dict[str, set[str]] = {}
        self._active_file_index = 0
        self._file_total = 0
        self.metadata_values = deepcopy(metadata_values) if metadata_values is not None else None
        self.metadata_overwrite = metadata_overwrite
        self.recording_plan = None if recording_plan is None else {
            path.resolve(): deepcopy(items) for path, items in recording_plan.items()
        }
        self.decoded_cache = decoded_cache if decoded_cache is not None else {}
        if self.metadata_values is not None:
            # Allocate once per batch, not once per sidecar.
            if not self.metadata_values.get("session_id"):
                self.metadata_values["session_id"] = new_session_id()
            build_metadata("validation.mf4", **self.metadata_values)

    def _emit(self, stage: str, message: str, current: int = 0, total: int = 0, file: Path | None = None):
        event = ProgressEvent(
            stage,
            message,
            current,
            total,
            file,
            file_index=self._active_file_index,
            file_total=self._file_total,
        )
        self.progress(event)
        log.info("%s: %s", stage, message)

    def _check_cancel(self):
        if self.cancel.is_set():
            raise CancelledError("Upload cancelled")

    def prepare_destination(self) -> None:
        if not self.destination:
            return
        self._emit("sharepoint", "Connecting to SharePoint")
        self.destination.prepare()

    def preview_upload_from_sd(self, source_root: Path) -> UploadPreview:
        if not self.destination:
            raise RuntimeError("Upload preview requires a SharePoint destination")
        source_root = source_root.expanduser().resolve()
        logs = discover_canedge_logs(source_root)
        self.prepare_destination()
        self._emit("scan", f"Found {len(logs)} CANedge logs on {source_root}")
        self._file_total = len(logs)
        self._emit("check", "Reading SharePoint upload record")
        uploaded = self._uploaded_positions()
        notes: list[str] = []
        fallback_devices: set[str] = set()
        for device_id, device_logs in groupby(logs, key=lambda log: log.device_id):
            newest = list(device_logs)[-1]
            last = uploaded.get(device_id)
            if last is None:
                fallback_devices.add(device_id)
                notes.append(f"{device_id}: no upload record yet, so SharePoint timestamps were used to find new logs.")
            elif newest.position < last:
                fallback_devices.add(device_id)
                notes.append(
                    f"{device_id}: card ends at session {newest.session} but session {last[0]} was already uploaded. "
                    "The card may have been reformatted, so SharePoint timestamps were used to find new logs."
                )

        latest_raw = None
        latest_raw_time = None
        if fallback_devices:
            self._emit("check", "Finding latest SharePoint raw log")
            latest_raw = self._latest_uploaded_raw()
            latest_raw_time = self._latest_raw_time(latest_raw)

        items: list[UploadPreviewItem] = []
        for index, entry in enumerate(logs, start=1):
            self._active_file_index = index
            self._check_cancel()
            if entry.device_id in fallback_devices:
                already_uploaded = latest_raw_time is not None and self._filesystem_time(entry.path) <= latest_raw_time
            else:
                already_uploaded = entry.position <= uploaded[entry.device_id]
            verb = "Skipping uploaded" if already_uploaded else "New"
            self._emit("preview", f"{verb} log {entry.label} ({index}/{len(logs)})", index, len(logs), entry.path)
            items.append(
                UploadPreviewItem(
                    source_path=entry.path,
                    raw_exists=already_uploaded,
                    device_id=entry.device_id,
                    session=entry.session,
                    split=entry.split,
                )
            )
            self._emit("file_complete", f"Previewed file {index} of {len(logs)}", index, len(logs), entry.path)

        for device_id, (session, split) in uploaded.items():
            skipped = sum(1 for item in items if item.device_id == device_id and item.raw_exists)
            if skipped and device_id not in fallback_devices:
                notes.append(f"{device_id}: {skipped} skipped (session {session} split {split} and earlier already uploaded).")
        timestamp_skipped = sum(1 for item in items if item.device_id in fallback_devices and item.raw_exists)
        if timestamp_skipped and latest_raw:
            notes.append(f"{timestamp_skipped} skipped (at or before latest SharePoint raw: {latest_raw[1]}).")
        return UploadPreview(
            source_root,
            items,
            decoded_filenames_known=not rules.requires_decoded_data(),
            notes=notes,
        )

    def upload_from_sd(self, source_root: Path, preview: UploadPreview | None = None) -> RunSummary:
        source_root = source_root.expanduser().resolve()
        if preview is None:
            preview = self.preview_upload_from_sd(source_root)
        upload_items = preview.upload_items
        files = [item.source_path for item in upload_items]
        summary = RunSummary(discovered=len(files))
        self._file_total = len(files)
        if not files:
            self._emit("scan", "No new CANedge logs to upload")
            return summary
        if not self.destination:
            raise RuntimeError("Upload requires a SharePoint destination")
        self.prepare_destination()
        summary.root_url = self.destination.root_url
        self._validate_plan(files)
        with tempfile.TemporaryDirectory(prefix="canedge-uploader-") as directory:
            self._process_files(
                files,
                source_root,
                Path(directory),
                summary,
                upload_decoded=True,
                upload_raw=True,
                skip_existing_decoded=True,
                overwrite_decoded=False,
                overwrite_raw=False,
                on_result=self._upload_state_recorder(upload_items),
            )
        return self._complete(summary)

    def _uploaded_positions(self) -> dict[str, tuple[int, int]]:
        devices = self.destination.read_upload_state().get("devices", {})
        return {device_id.upper(): (int(entry["session"]), int(entry["split"])) for device_id, entry in devices.items()}

    def _upload_state_recorder(self, items: list[UploadPreviewItem]) -> Callable[[Path, bool, str], None]:
        """Advance each device's upload record only across an unbroken run of successful files."""
        by_path = {item.source_path: item for item in items}
        stalled: set[str] = set()

        def record(source: Path, ok: bool, raw_filename: str = "") -> None:
            item = by_path.get(source)
            if item is None or not item.device_id or item.device_id in stalled:
                return
            if not ok:
                stalled.add(item.device_id)
                return
            try:
                self._record_uploaded(item, raw_filename)
            except CancelledError:
                raise
            except Exception as exc:
                stalled.add(item.device_id)
                log.exception("Failed to update upload record for %s", source)
                self._emit("error", f"Could not update SharePoint upload record: {exc}", file=source)

        return record

    def _record_uploaded(self, item: UploadPreviewItem, raw_filename: str = "") -> None:
        state = self.destination.read_upload_state()
        devices = state.setdefault("devices", {})
        current = devices.get(item.device_id)
        if current and (int(current["session"]), int(current["split"])) >= (item.session, item.split):
            return
        devices[item.device_id] = {
            "session": item.session,
            "split": item.split,
            "raw": raw_filename,
            "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        state["version"] = UPLOAD_STATE_VERSION
        self.destination.write_upload_state(state)
        self._emit("state", f"Recorded {item.device_id} session {item.session} split {item.split} as uploaded", file=item.source_path)

    def decode_local(self, inputs: list[Path], output_dir: Path) -> RunSummary:
        files = mf4_inputs(inputs)
        self._validate_plan(files)
        output_dir = output_dir.expanduser().resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        source_root = self._common_root(files)
        summary = RunSummary(discovered=len(files))
        self._file_total = len(files)
        self._process_files(
            files,
            source_root,
            output_dir,
            summary,
            upload_decoded=False,
            upload_raw=False,
            skip_existing_decoded=False,
            overwrite_decoded=True,
            overwrite_raw=False,
        )
        return self._complete(summary)

    def list_cloud_days(self) -> list[CloudDay]:
        if not self.destination:
            raise RuntimeError("Cloud day listing requires a SharePoint destination")
        self.prepare_destination()
        days: list[CloudDay] = []
        for name in self.destination.list_date_folders():
            days.append(CloudDay(name=name, raw_count=len(self.destination.raw_items_in_date(name))))
        return days

    def redecode_cloud_days(self, days: list[str]) -> RunSummary:
        if not self.destination:
            raise RuntimeError("Cloud re-decode requires a SharePoint destination")
        self.prepare_destination()
        day_items = [(day, self.destination.raw_items_in_date(day)) for day in days]
        raw_items = [(day, item) for day, items in day_items for item in items]
        summary = RunSummary(discovered=len(raw_items), root_url=self.destination.root_url)
        self._file_total = len(raw_items)
        if not raw_items:
            self._emit("scan", "No raw MF4 files were found in the selected cloud days")
            return self._complete(summary)

        with tempfile.TemporaryDirectory(prefix="canedge-cloud-redecode-") as directory:
            work_dir = Path(directory)
            dbcs = discover_dbcs(self.settings.dbc_dir)
            index = 0
            for day, items in day_items:
                downloaded: list[tuple[int, Path]] = []
                for item in items:
                    index += 1
                    self._active_file_index = index
                    self._check_cancel()
                    local_raw = work_dir / day / "Raw" / str(item["name"])
                    local_raw.parent.mkdir(parents=True, exist_ok=True)
                    self._emit("download", f"Downloading Raw/{item['name']} from {day}", index, len(raw_items), local_raw)
                    self.destination.download_item(item["id"], local_raw, self._download_progress(local_raw))
                    downloaded.append((index, local_raw))
                self._check_cancel()
                self._emit("cleanup", f"Clearing decoded MF4 files for {day}")
                self.destination.delete_decoded_files(day)
                for file_index, local_raw in downloaded:
                    self._active_file_index = file_index
                    if MANAGED_RAW_RE.search(local_raw.name):
                        self._redecode_managed(local_raw, day, work_dir, dbcs, summary)
                        continue
                    self._process_one(
                        local_raw,
                        work_dir,
                        dbcs,
                        work_dir,
                        summary,
                        upload_decoded=True,
                        upload_raw=False,
                        skip_existing_decoded=False,
                        overwrite_decoded=True,
                        overwrite_raw=False,
                    )
        return self._complete(summary)

    def run(self, source_root: Path, output_dir: Path | None = None) -> RunSummary:
        if self.destination:
            return self.upload_from_sd(source_root)
        if output_dir is None:
            output_dir = Path("decoded_output")
        return self.decode_local([source_root], output_dir)

    def _process_files(
        self,
        files: list[Path],
        source_root: Path,
        work_dir: Path,
        summary: RunSummary,
        *,
        upload_decoded: bool,
        upload_raw: bool,
        skip_existing_decoded: bool,
        overwrite_decoded: bool,
        overwrite_raw: bool,
        on_result: Callable[[Path, bool, str], None] | None = None,
    ) -> None:
        dbcs = discover_dbcs(self.settings.dbc_dir)
        if not files:
            self._emit("scan", "No MF4 files were found")
            return
        self._emit("scan", f"Processing {len(files)} MF4 files with {len(dbcs)} DBC files")
        with nullcontext(work_dir):
            work_dir.mkdir(parents=True, exist_ok=True)
            for index, source in enumerate(files, start=1):
                self._active_file_index = index
                self._check_cancel()
                self._emit("file", f"Inspecting {source.name} ({index}/{len(files)})", index, len(files), source)
                try:
                    if self.recording_plan is not None:
                        raw_filename = self._process_planned(source, source_root, dbcs, work_dir, summary, upload_raw)
                    else:
                        raw_filename = self._process_one(
                            source,
                            source_root,
                            dbcs,
                            work_dir,
                            summary,
                            upload_decoded=upload_decoded,
                            upload_raw=upload_raw,
                            skip_existing_decoded=skip_existing_decoded,
                            overwrite_decoded=overwrite_decoded,
                            overwrite_raw=overwrite_raw,
                        )
                except CancelledError:
                    raise
                except Exception as exc:
                    summary.failed += 1
                    log.exception("Failed to process %s", source)
                    self._emit("error", f"{source}: {exc}", index, len(files), source)
                    if on_result:
                        on_result(source, False)
                else:
                    if on_result:
                        on_result(source, True, raw_filename or "")
                finally:
                    if not self.cancel.is_set():
                        self._emit("file_complete", f"Finished file {index} of {len(files)}", index, len(files), source)

    def inspect_recordings(self, files: list[Path], root: Path) -> dict[Path, RecordingInfo]:
        from asammdf import MDF

        details = {}
        for index, source in enumerate(files, 1):
            self._check_cancel()
            self._emit("inspect", f"Reading timing for {source}", index, len(files), source)
            device = self._device_id(source, root)
            try:
                signature = file_signature(source)
                with MDF(str(source)) as raw:
                    context = self._context_from_mdf(raw, source, root)
                details[source] = RecordingInfo(context.start_time, context.duration_seconds, device, signature)
            except (CancelledError, MemoryError):
                raise
            except Exception as exc:
                log.warning("Could not inspect %s", source, exc_info=True)
                details[source] = RecordingInfo(device=device, error=str(exc))
        return details

    def _decode(self, raw, source: Path, dbcs: list[Path]):
        self._check_cancel()
        return raw.extract_bus_logging(
            database_files={"CAN": [(str(path), self.settings.decode_can_bus) for path in dbcs]},
            version="4.10", progress=self._decode_progress(source),
        )

    @staticmethod
    def _device_id(source: Path, source_root: Path) -> str:
        device = source.parent.parent.name
        return device.upper() if CANEDGE_DEVICE_RE.fullmatch(device) else infer_device_id(source, source_root)

    def _process_one(
        self,
        source: Path,
        source_root: Path,
        dbcs: list[Path],
        work_dir: Path,
        summary: RunSummary,
        *,
        upload_decoded: bool,
        upload_raw: bool,
        skip_existing_decoded: bool,
        overwrite_decoded: bool,
        overwrite_raw: bool,
    ) -> str:
        """Process one log and return its raw artifact filename."""
        try:
            from asammdf import MDF
        except ImportError as exc:
            raise RuntimeError("asammdf is not installed. Run: pip install -e .") from exc

        raw = MDF(str(source))
        decoded = None
        try:
            context = self._context_from_mdf(raw, source, source_root)
            raw_plan = make_raw_artifact_plan(context)
            plans = None
            if not rules.requires_decoded_data():
                plans = make_artifact_plans(context, rules.build_segments(None, context))
                if upload_decoded and skip_existing_decoded and self._all_remote(plans):
                    summary.skipped += len(plans)
                    for plan in plans:
                        self._write_metadata(work_dir, plan, context, summary, upload=True)
                    if upload_raw:
                        self._upload_or_skip_raw(source, raw_plan, summary, overwrite_raw)
                        self._write_metadata(work_dir, raw_plan, context, summary, upload=True, subfolder="Raw")
                    return raw_plan.filename

            self._emit("decode", f"Decoding {source.name}", file=source)
            decoded = self._decode(raw, source, dbcs)
            clean_can_source_names(decoded)
            decoded.header.start_time = context.start_time
            summary.decoded += 1
            if plans is None:
                plans = make_artifact_plans(context, rules.build_segments(decoded, context))

            for plan in plans:
                if upload_decoded and skip_existing_decoded:
                    self._remote_names(plan.calendar_date)
                    if plan.filename in self._remote_name_cache.get(plan.calendar_date, set()):
                        summary.skipped += 1
                        self._emit("skip", f"Already uploaded: {plan.filename}", file=source)
                        self._write_metadata(work_dir, plan, context, summary, upload=True)
                        continue
                output = work_dir / plan.filename
                self._save_decoded_artifact(decoded, plan, output, source)
                if upload_decoded:
                    self._upload_decoded(output, plan, summary, overwrite_decoded, source)
                else:
                    summary.saved += 1
                    self._emit("saved", f"Saved {output}", file=source)
                self._write_metadata(work_dir, plan, context, summary, upload=upload_decoded)

            if upload_raw:
                self._upload_or_skip_raw(source, raw_plan, summary, overwrite_raw)
                self._write_metadata(work_dir, raw_plan, context, summary, upload=True, subfolder="Raw")
            return raw_plan.filename
        finally:
            if decoded is not None:
                decoded.close()
            raw.close()

    def _write_metadata(
        self, work_dir: Path, plan: ArtifactPlan, context: RecordingContext,
        summary: RunSummary, *, upload: bool, subfolder: str | None = None,
    ) -> None:
        # Pair JSON with the filename
        if self.metadata_values is None:
            return
        self._check_cancel()
        output_dir = work_dir / subfolder if subfolder else work_dir
        mf4_path = output_dir / plan.filename
        json_path = sidecar_path(mf4_path)
        if upload:
            names = self._raw_remote_names(plan.calendar_date) if subfolder == "Raw" else self._remote_names(plan.calendar_date)
            exists = json_path.name in names
        else:
            exists = json_path.exists()
        if exists and not self.metadata_overwrite:
            summary.skipped += 1
            self._emit("metadata", f"Keeping existing metadata: {json_path.name}", file=context.source_path)
            return
        start = plan.segment.start or 0.0
        stop = context.duration_seconds if plan.segment.stop is None else plan.segment.stop
        # Combine user inputs with automatically generated info about the recording
        metadata = build_metadata(
            mf4_path, **self.metadata_values, start_time=plan.start_time,
            duration_seconds=stop - start, device_id=context.device_id,
        )
        # Ensure output directory exists
        output_dir.mkdir(parents=True, exist_ok=True)
        # Upload staging files can be regenerated; remote replacement is guarded above.
        # Write the metadata to disk file
        save_metadata(metadata, mf4_path, overwrite=upload or self.metadata_overwrite)
        self._emit("metadata", f"{'Uploading' if upload else 'Saved'} metadata: {json_path.name}", file=context.source_path)
        if upload:
            result = self.destination.upload_file(
                json_path, plan.calendar_date,
                self._upload_progress(context.source_path, json_path.name),
                overwrite=self.metadata_overwrite, subfolder=subfolder,
            )
            summary.uploaded += 1
            summary.uploaded_urls.append(str(result.get("webUrl", "")))
            names.add(json_path.name)
        else:
            summary.saved += 1

    def _context_from_mdf(self, raw, source: Path, source_root: Path) -> RecordingContext:
        local_start = eastern_time(raw.header.start_time, self.settings.timezone)
        return RecordingContext(
            source_path=source,
            source_root=source_root,
            source_digest="",
            dbc_digest="",
            start_time=local_start,
            device_id=self._device_id(source, source_root),
            duration_seconds=self._recording_duration(raw),
        )

    def _save_decoded_artifact(self, decoded, plan: ArtifactPlan, output: Path, source: Path) -> None:
        self._check_cancel()
        artifact = decoded
        owns_artifact = False
        if plan.segment.start is not None or plan.segment.stop is not None:
            artifact = decoded.cut(start=plan.segment.start, stop=plan.segment.stop, whence=0)
            owns_artifact = True
        try:
            artifact.header.start_time = plan.start_time
            self._emit("save", f"Writing {plan.filename}", file=source)
            artifact.save(str(output), overwrite=True, compression=2)
        finally:
            if owns_artifact:
                artifact.close()

    def _upload_decoded(
        self,
        output: Path,
        plan: ArtifactPlan,
        summary: RunSummary,
        overwrite_decoded: bool,
        source: Path,
    ) -> None:
        self._emit("upload", f"Uploading {plan.filename}", file=source)
        result = self.destination.upload_file(
            output,
            plan.calendar_date,
            self._upload_progress(source, plan.filename),
            overwrite=overwrite_decoded,
        )
        summary.uploaded += 1
        summary.uploaded_urls.append(str(result.get("webUrl", "")))
        self._remote_name_cache.setdefault(plan.calendar_date, set()).add(plan.filename)

    def _upload_or_skip_raw(
        self,
        source: Path,
        raw_plan: ArtifactPlan,
        summary: RunSummary,
        overwrite_raw: bool,
    ) -> None:
        if not overwrite_raw and raw_plan.filename in self._raw_remote_names(raw_plan.calendar_date):
            summary.skipped += 1
            self._emit("skip", f"Already uploaded: Raw/{raw_plan.filename}", file=source)
            return
        self._emit("upload", f"Uploading Raw/{raw_plan.filename}", file=source)
        result = self.destination.upload_file(
            source,
            raw_plan.calendar_date,
            self._upload_progress(source, f"Raw/{raw_plan.filename}"),
            overwrite=overwrite_raw,
            subfolder="Raw",
            upload_name=raw_plan.filename,
        )
        summary.uploaded += 1
        summary.uploaded_urls.append(str(result.get("webUrl", "")))
        self._remote_name_cache.setdefault(f"{raw_plan.calendar_date}/Raw", set()).add(raw_plan.filename)

    def _decode_progress(self, source: Path):
        def progress(current, total):
            self._check_cancel()
            self.progress(
                ProgressEvent(
                    "decode",
                    f"Decoding {source.name}",
                    current,
                    total,
                    source,
                    file_index=self._active_file_index,
                    file_total=self._file_total,
                )
            )

        return progress

    def _download_progress(self, path: Path):
        def progress(current, total):
            self._check_cancel()
            self.progress(
                ProgressEvent(
                    "download",
                    f"Downloading {path.name}",
                    current,
                    total,
                    path,
                    file_index=self._active_file_index,
                    file_total=self._file_total,
                )
            )

        return progress

    def _upload_progress(self, source: Path, filename: str):
        def progress(current, total):
            self._check_cancel()
            self.progress(
                ProgressEvent(
                    "upload",
                    f"Uploading {filename}",
                    current,
                    total,
                    source,
                    file_index=self._active_file_index,
                    file_total=self._file_total,
                )
            )

        return progress

    def _all_remote(self, plans: list[ArtifactPlan]) -> bool:
        for plan in plans:
            if plan.filename not in self._remote_names(plan.calendar_date):
                return False
        return True

    def _remote_names(self, calendar_date: str) -> set[str]:
        if calendar_date not in self._remote_name_cache:
            self._remote_name_cache[calendar_date] = self.destination.names_in_date(calendar_date)
        return self._remote_name_cache[calendar_date]

    def _raw_remote_names(self, calendar_date: str) -> set[str]:
        cache_key = f"{calendar_date}/Raw"
        if cache_key not in self._remote_name_cache:
            self._remote_name_cache[cache_key] = self.destination.names_in_date(calendar_date, subfolder="Raw")
        return self._remote_name_cache[cache_key]

    def _latest_uploaded_raw(self) -> tuple[str, str] | None:
        for day in self.destination.list_date_folders():
            self._check_cancel()
            names = [
                str(item.get("name", ""))
                for item in self.destination.raw_items_in_date(day)
                if RAW_UPLOAD_FILENAME_RE.match(str(item.get("name", "")))
                and not MANAGED_RAW_RE.search(str(item.get("name", "")))
            ]
            if names:
                return day, max(names)
        return None

    def _latest_raw_time(self, latest_raw: tuple[str, str] | None) -> datetime | None:
        if latest_raw is None:
            return None
        match = RAW_UPLOAD_TIMESTAMP_RE.match(latest_raw[1])
        if not match:
            return None
        value = f"{match.group(1)} {match.group(2).replace('-', ':')}"
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo(self.settings.timezone))

    def _filesystem_time(self, path: Path) -> datetime:
        stat = path.stat()
        return datetime.fromtimestamp(max(stat.st_ctime, stat.st_mtime), ZoneInfo(self.settings.timezone))

    def _recording_duration(self, mdf) -> float:
        last_timestamp = getattr(mdf, "last_timestamp", None)
        if last_timestamp is not None:
            try:
                value = float(last_timestamp)
                if math.isfinite(value):
                    return max(0.0, value)
            except (TypeError, ValueError):
                pass

        duration = 0.0
        for group_index, _group in enumerate(getattr(mdf, "groups", [])):
            try:
                master = mdf.get_master(group_index)
            except Exception:
                log.debug("Unable to read master timestamps for MDF group %s", group_index, exc_info=True)
                continue
            if len(master):
                value = float(master[-1])
                if math.isfinite(value):
                    duration = max(duration, value)
        return duration

    def _common_root(self, files: list[Path]) -> Path:
        if not files:
            return Path.cwd()
        common = Path(os.path.commonpath([str(path) for path in files]))
        return common if common.is_dir() else common.parent

    def _complete(self, summary: RunSummary) -> RunSummary:
        completed = f"{summary.uploaded} uploaded" if self.destination else f"{summary.saved} saved locally"
        self._emit(
            "complete",
            f"Done: {completed}, {summary.skipped} skipped, {summary.failed} failed",
            summary.discovered,
            summary.discovered,
        )
        return summary