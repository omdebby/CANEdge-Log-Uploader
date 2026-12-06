from __future__ import annotations

import logging
import json
from datetime import date
import queue
import re
import threading
from tempfile import TemporaryDirectory
import webbrowser
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import tkinter as tk

from .config import load_settings
from .files import detect_removable_source, mf4_inputs
from .logging_setup import configure_logging
from .metadata import build_metadata, new_session_id
from .models import CloudDay, ProgressEvent, RunSummary, UploadPreview
from .pipeline import CancelledError, Processor
from .recording_review import RecordingReview
from .sharepoint import GraphClient, SharePointDestination

log = logging.getLogger(__name__)


def _device_login_details(message: str) -> tuple[str, str]:
    match = re.search(r"open the page (https://\S+) and enter the code ([A-Z0-9]+)", message, re.IGNORECASE)
    return (match.group(1), match.group(2)) if match else ("https://login.microsoft.com/device", "")


def _overall_percent(event: ProgressEvent) -> float:
    if event.stage == "complete":
        return 100.0
    if event.file_total <= 0 or event.file_index <= 0:
        return 0.0
    stage_fraction = {
        "file": 0.02,
        "cleanup": 0.02,
        "download": 0.18,
        "skip": 1.0,
        "error": 1.0,
        "save": 0.78,
        "saved": 0.82,
        "upload": 0.82,
        "file_complete": 1.0,
    }.get(event.stage, 0.0)
    if event.stage == "decode":
        inner = event.current / event.total if event.total else 0.0
        stage_fraction = 0.2 + 0.58 * min(1.0, inner)
    elif event.stage == "download" and event.total:
        inner = event.current / event.total
        stage_fraction = 0.02 + 0.18 * min(1.0, inner)
    elif event.stage == "upload" and event.total:
        inner = event.current / event.total
        stage_fraction = 0.82 + 0.18 * min(1.0, inner)
    completed_before = event.file_index - 1
    return min(100.0, (completed_before + stage_fraction) / event.file_total * 100.0)


class UploaderWindow(RecordingReview):
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("CANedge Log Uploader")
        self.root.geometry("940x860")
        self.root.minsize(820, 800)
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.open_target = ""
        self._progress_buckets: dict[str, int] = {}
        self.log_file = configure_logging()
        self.settings_preview = load_settings()
        detected = detect_removable_source()
        self.mode = tk.StringVar(value="upload")
        self.sd_source = tk.StringVar(value=str(detected) if detected else "")
        self.sharepoint_path = tk.StringVar(value=self.settings_preview.output_parent_sp_path)
        self.local_output = tk.StringVar(value=str(Path("decoded_output")))
        self.local_inputs: list[Path] = []
        self.cloud_days: list[CloudDay] = []
        self.day_vars: list[tuple[CloudDay, tk.BooleanVar]] = []
        self.upload_preview: UploadPreview | None = None
        self.preview_source = ""
        self.decoded_cache = {}
        self.preview_cache_dir = TemporaryDirectory(prefix='canedge-preview-')
        self.metadata_enabled = tk.BooleanVar(value=True)
        self.legacy_metadata_enabled = True
        self.metadata_overwrite = tk.BooleanVar(value=False)
        self.metadata_vars = {
            name: tk.StringVar() for name in (
                "driver", "track", "purpose", "rear_wing", "front_wing",
                "tire_pressure_psi", "weather", "session_id", "session_date", "aero_package",
                "temperature_f", "track_condition", "front_spring_rate", "rear_spring_rate",
                "spring_rate_unit", "time_reference",
            )
        }
        self.metadata_vars["session_id"].set(new_session_id())
        self.metadata_vars["session_date"].set(date.today().isoformat())
        self.metadata_vars["spring_rate_unit"].set("N/mm")
        self.metadata_vars["time_reference"].set("UTC")
        self._worker_sharepoint_path = self.sharepoint_path.get().strip()
        self.status = tk.StringVar(value=self._initial_status(detected))
        self.file_count = tk.StringVar(value="0 / 0 files")
        self.progress_value = tk.DoubleVar(value=0)
        self._build()
        self._sync_mode()
        self.root.after(100, self._drain_events)
        self.root.protocol('WM_DELETE_WINDOW', self._close)

    def _initial_status(self, detected: Path | None) -> str:
        if detected:
            return f"Detected removable drive: {detected}"
        return "No removable drive detected. Choose the SD card root folder."

    def _build(self):
        outer = ttk.Frame(self.root, padding=20)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="CANedge Log Uploader", font=("Segoe UI", 18, "bold")).pack(anchor="w")
        ttk.Label(outer, text="Upload raw SD logs to SharePoint, then decode with bundled DBCs.").pack(anchor="w", pady=(2, 16))

        modes = ttk.Frame(outer)
        modes.pack(fill="x")
        for label, value in (
            ("Upload from SD", "upload"),
            ("Re-decode existing", "redecode"),
            ("Local decode", "local"),
        ):
            ttk.Radiobutton(modes, text=label, value=value, variable=self.mode, command=self._sync_mode).pack(
                side="left", padx=(0, 18)
            )

        self.upload_frame = ttk.LabelFrame(outer, text="Upload from SD", padding=14)
        self.upload_frame.pack(fill="x", pady=(14, 0))
        row = ttk.Frame(self.upload_frame)
        row.pack(fill="x")
        ttk.Label(row, text="SD card", width=14).pack(side="left")
        ttk.Entry(row, textvariable=self.sd_source).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Choose SD Card…", command=self._browse_sd).pack(side="left", padx=(8, 0))
        ttk.Label(
            self.upload_frame,
            text="Select the SD card itself. You do not need to open LOGS, CANEDGE_OUTPUT, or any logger subfolder.",
            foreground="#555",
            wraplength=760,
        ).pack(anchor="w", pady=(8, 0))
        self.preview_button = ttk.Button(self.upload_frame, text="Preview Upload", command=self._preview_upload)
        self.preview_button.pack(anchor="w", pady=(12, 0))

        self.redecode_frame = ttk.LabelFrame(outer, text="Re-decode Uploaded Logs", padding=14)
        row = ttk.Frame(self.redecode_frame)
        row.pack(fill="x")
        ttk.Label(row, text="Days", width=14).pack(side="left", anchor="n")
        self.days_canvas = tk.Canvas(row, height=150, highlightthickness=1, highlightbackground="#d0d0d0")
        self.days_frame = ttk.Frame(self.days_canvas)
        self.days_window = self.days_canvas.create_window((0, 0), window=self.days_frame, anchor="nw")
        self.days_canvas.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(row, orient="vertical", command=self.days_canvas.yview)
        self.days_canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="left", fill="y")
        ttk.Button(row, text="Load Days", command=self._load_cloud_days).pack(side="left", padx=(8, 0), anchor="n")
        self.days_frame.bind("<Configure>", self._sync_days_scrollregion)
        self.days_canvas.bind("<Configure>", self._sync_days_width)
        ttk.Label(
            self.redecode_frame,
            text="Select one or more date folders. The app reads each date's Raw folder, clears decoded MF4s for that date, and writes fresh decoded outputs.",
            foreground="#555",
            wraplength=760,
        ).pack(anchor="w", pady=(8, 0))

        self.local_frame = ttk.LabelFrame(outer, text="Local Decode", padding=14)
        input_row = ttk.Frame(self.local_frame)
        input_row.pack(fill="x")
        ttk.Button(input_row, text="Choose MF4 Files…", command=self._choose_local_files).pack(side="left")
        ttk.Button(input_row, text="Choose Folder…", command=self._choose_local_folder).pack(side="left", padx=(8, 0))
        self.local_input_label = ttk.Label(input_row, text="No MF4 files selected", foreground="#555")
        self.local_input_label.pack(side="left", padx=(12, 0))
        output_row = ttk.Frame(self.local_frame)
        output_row.pack(fill="x", pady=(10, 0))
        ttk.Label(output_row, text="Output", width=14).pack(side="left")
        ttk.Entry(output_row, textvariable=self.local_output).pack(side="left", fill="x", expand=True)
        ttk.Button(output_row, text="Choose Output…", command=self._browse_local_output).pack(side="left", padx=(8, 0))

        self.details = ttk.Notebook(outer)
        self.details.pack(fill="both", expand=True, pady=(14, 0))
        self.recording_frame = ttk.Frame(self.details, padding=8)
        self.details.add(self.recording_frame, text="Recordings")
        self._build_review(self.recording_frame)
        self.metadata_frame = ttk.Frame(self.details, padding=10)
        self.details.add(self.metadata_frame, text="Test Run Metadata")
        self._build_metadata_form(self.metadata_frame)
        self.preview_frame = ttk.Frame(self.details, padding=8)
        self.details.add(self.preview_frame, text="Upload Preview")
        self.preview_text = tk.Text(self.preview_frame, height=8, state="disabled", wrap="word", font=("Consolas", 9))
        self.preview_text.pack(fill="both", expand=True)

        self.progress_header = ttk.Frame(outer)
        self.progress_header.pack(fill="x", pady=(14, 6))
        ttk.Label(self.progress_header, textvariable=self.status, wraplength=640).pack(side="left", anchor="w")
        ttk.Label(self.progress_header, textvariable=self.file_count, font=("Segoe UI", 10, "bold")).pack(side="right")
        self.progress = ttk.Progressbar(outer, variable=self.progress_value, maximum=100)
        self.progress.pack(fill="x")

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=12)
        self.start_button = ttk.Button(buttons, text="Start", command=self._start)
        self.start_button.pack(side="left")
        self.cancel_button = ttk.Button(buttons, text="Cancel", command=self.cancel_event.set, state="disabled")
        self.cancel_button.pack(side="left", padx=8)
        self.open_button = ttk.Button(buttons, text="Open Destination", command=self._open_destination, state="disabled")
        self.open_button.pack(side="right")

        log_frame = ttk.LabelFrame(outer, text="Activity", padding=8)
        log_frame.pack(fill="both", expand=True)
        self.activity = tk.Text(log_frame, height=4, state="disabled", wrap="word", font=("Consolas", 9))
        activity_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.activity.yview)
        self.activity.configure(yscrollcommand=activity_scroll.set)
        self.activity.pack(side="left", fill="both", expand=True)
        activity_scroll.pack(side="right", fill="y")
        ttk.Label(outer, text=f"Debug log: {self.log_file}", foreground="#666").pack(anchor="w", pady=(8, 0))

    def _sync_mode(self):
        redecode = self.mode.get() == "redecode"
        if redecode and self.metadata_targets:
            self.metadata_targets = []
            self.metadata_apply_button.state(["disabled"])
        self.details.tab(self.recording_frame, state="disabled" if redecode else "normal")
        if redecode:
            self.details.select(self.metadata_frame)
            self.metadata_enabled.set(self.legacy_metadata_enabled)
            self.metadata_enabled_check.pack(anchor="w", before=self.metadata_target_heading)
            self.metadata_apply_button.pack_forget()
            self.metadata_target_label.set("Re-decode metadata applies to legacy recordings.")
        else:
            self.metadata_enabled.set(True)
            self.metadata_enabled_check.pack_forget()
            self.metadata_apply_button.pack(anchor="w", pady=3)
            self.metadata_target_label.set("Choose recordings to edit their metadata.")
        self._sync_metadata_form()
        self.upload_frame.pack_forget()
        self.redecode_frame.pack_forget()
        self.local_frame.pack_forget()
        if self.mode.get() == "upload":
            self.upload_frame.pack(fill="x", pady=(14, 0), before=self.details)
            self.details.tab(self.preview_frame, state="normal")
            self.start_button.configure(text="Upload", state="normal" if self.upload_preview and self.review_mode == "upload" else "disabled")
        elif self.mode.get() == "redecode":
            self.redecode_frame.pack(fill="both", expand=True, pady=(14, 0), before=self.details)
            self.details.tab(self.preview_frame, state="disabled")
            self.start_button.configure(text="Re-decode", state="normal")
        else:
            self.local_frame.pack(fill="x", pady=(14, 0), before=self.details)
            self.details.tab(self.preview_frame, state="disabled")
            self.start_button.configure(text="Decode Locally", state="normal" if self.review_mode == "local" else "disabled")

    def _build_metadata_form(self, parent):
        self.metadata_enabled_check = ttk.Checkbutton(parent, text="Create JSON metadata for this session",
                        variable=self.metadata_enabled, command=self._toggle_legacy_metadata)
        self.metadata_target_label = tk.StringVar(value="Choose recordings to edit their metadata.")
        self.metadata_target_heading = ttk.Label(parent, textvariable=self.metadata_target_label, wraplength=720)
        self.metadata_target_heading.pack(anchor="w", pady=(2, 6))
        self.metadata_apply_button = ttk.Button(parent, text="Save Recording Metadata",
                                                command=self._save_review_metadata, state="disabled")
        self.metadata_apply_button.pack(anchor="w", pady=3)
        tabs = ttk.Notebook(parent)
        tabs.pack(fill="both", expand=True)
        self.metadata_entries = []
        groups = (
            ("Session", (("Session ID *", "session_id"), ("Date (YYYY-MM-DD) *", "session_date"),
                         ("Driver *", "driver"), ("Location *", "track"),
                         ("Test type *", "purpose"), ("Time reference *", "time_reference"))),
            ("Vehicle", (("Aero package", "aero_package"), ("Tire pressure (psi)", "tire_pressure_psi"),
                         ("Front wing", "front_wing"), ("Rear wing", "rear_wing"),
                         ("Front spring rate", "front_spring_rate"), ("Rear spring rate", "rear_spring_rate"),
                         ("Spring units (N/mm or lb/in)", "spring_rate_unit"))),
            ("Environment", (("Temperature (°F)", "temperature_f"), ("Track condition", "track_condition"),
                             ("Weather", "weather"))),
        )
        for title, fields in groups:
            frame = ttk.Frame(tabs, padding=8)
            tabs.add(frame, text=title)
            for index, (label, name) in enumerate(fields):
                row, col = index // 2, (index % 2) * 2
                ttk.Label(frame, text=label).grid(row=row, column=col, sticky="w", padx=(0, 6), pady=4)
                entry = ttk.Entry(frame, textvariable=self.metadata_vars[name], width=22)
                entry.grid(row=row, column=col + 1, sticky="ew", padx=(0, 12), pady=4)
                self.metadata_entries.append(entry)
            frame.columnconfigure(1, weight=1)
            frame.columnconfigure(3, weight=1)
            if title == "Session":
                button = ttk.Button(frame, text="New session ID", command=self._new_session)
                button.grid(row=3, column=0, sticky="w", pady=4)
                self.metadata_entries.append(button)
                ttk.Label(frame, text="Notes").grid(row=4, column=0, sticky="nw")
                self.metadata_notes = tk.Text(frame, height=2, wrap="word", font=("Segoe UI", 9))
                self.metadata_notes.grid(row=4, column=1, columnspan=3, sticky="ew")
        advanced = ttk.Frame(tabs, padding=8)
        tabs.add(advanced, text="Extensions")
        ttk.Label(advanced, text='Extra fields (JSON object), e.g. {"vehicle": {"damper_clicks": 4}}',
                  wraplength=720).pack(anchor="w")
        self.metadata_extensions = tk.Text(advanced, height=3, wrap="word")
        self.metadata_extensions.insert("1.0", "{}")
        self.metadata_extensions.pack(fill="both", expand=True)
        ttk.Label(advanced, text='Linked sources (JSON array): recording_id, type, format, file; optional start_time with timezone. '
                  'These are references only; GPS/video files are not uploaded or decoded.', wraplength=720).pack(anchor="w")
        self.metadata_sources = tk.Text(advanced, height=3, wrap="word")
        self.metadata_sources.insert("1.0", "[]")
        self.metadata_sources.pack(fill="both", expand=True)
        self.metadata_replace_check = ttk.Checkbutton(
            parent, text="Replace existing JSON metadata (otherwise keep it)", variable=self.metadata_overwrite)
        self.metadata_replace_check.pack(anchor="w", pady=(4, 0))
        self._sync_metadata_form()

    def _toggle_legacy_metadata(self):
        self.legacy_metadata_enabled = self.metadata_enabled.get()
        self._sync_metadata_form()

    def _load_metadata_form(self, values):
        for name, variable in self.metadata_vars.items():
            value = values.get(name)
            variable.set("" if value is None else str(value))
        for widget, value in (
            (self.metadata_notes, values.get("notes", "")),
            (self.metadata_extensions, json.dumps(values.get("extensions", {}), indent=2)),
            (self.metadata_sources, json.dumps(values.get("data_sources", []), indent=2)),
        ):
            widget.delete("1.0", "end")
            widget.insert("1.0", value)

    def _close(self):
        if self.worker and self.worker.is_alive():
            self.cancel_event.set()
            self.root.after(100, self._close)
            return
        self.preview_cache_dir.cleanup()
        self.root.destroy()

    def _new_session(self):
        self.metadata_vars["session_id"].set(new_session_id())
        self.metadata_vars["session_date"].set(date.today().isoformat())

    def _sync_metadata_form(self):
        state = "normal" if self.metadata_enabled.get() else "disabled"
        for entry in self.metadata_entries:
            entry.configure(state=state)
        for widget in (self.metadata_notes, self.metadata_extensions, self.metadata_sources,
                       self.metadata_replace_check):
            widget.configure(state=state)

    def _metadata_values(self):
        if not self.metadata_enabled.get():
            return None
        values = {name: variable.get().strip() for name, variable in self.metadata_vars.items()}
        for field in ("tire_pressure_psi", "temperature_f", "front_spring_rate", "rear_spring_rate"):
            try:
                values[field] = float(values[field]) if values[field] else None
            except ValueError as exc:
                raise ValueError(f"{field.replace('_', ' ')} must be a number, or blank if unknown.") from exc
        if not values["session_id"] or not values["session_date"]:
            raise ValueError("Session ID and date are required. Use New session ID to generate them.")
        values["notes"] = self.metadata_notes.get("1.0", "end-1c").strip()
        for key, widget, default in (("extensions", self.metadata_extensions, "{}"),
                                     ("data_sources", self.metadata_sources, "[]")):
            try:
                values[key] = json.loads(widget.get("1.0", "end-1c").strip() or default)
            except ValueError as exc:
                raise ValueError(f"Invalid {key} JSON: {exc}") from exc
        build_metadata("validation.mf4", **values)
        return values

    def _sync_days_scrollregion(self, _event=None):
        self.days_canvas.configure(scrollregion=self.days_canvas.bbox("all"))

    def _sync_days_width(self, event):
        self.days_canvas.itemconfigure(self.days_window, width=event.width)

    def _browse_sd(self):
        selected = filedialog.askdirectory(title="Select the SD card root folder")
        if selected:
            self.sd_source.set(selected)
            self.upload_preview = None
            self.preview_source = ""
            self._preview_upload()

    def _browse_local_output(self):
        selected = filedialog.askdirectory(title="Select local output folder")
        if selected:
            self.local_output.set(selected)

    def _choose_local_files(self):
        selected = filedialog.askopenfilenames(title="Select MF4 files", filetypes=[("MF4 files", "*.mf4 *.MF4")])
        if selected:
            self.local_inputs = [Path(path) for path in selected]
            self.local_input_label.configure(text=f"{len(self.local_inputs)} files selected")
            self._start_worker("local discovery", self._run_local_review, self.local_inputs)

    def _choose_local_folder(self):
        selected = filedialog.askdirectory(title="Select folder containing MF4 files")
        if selected:
            self.local_inputs = [Path(selected)]
            self.local_input_label.configure(text=f"Folder: {selected}")
            self._start_worker("local discovery", self._run_local_review, self.local_inputs)

    def _preview_upload(self):
        source = Path(self.sd_source.get()).expanduser()
        if not source.is_dir():
            messagebox.showerror("SD card required", "Select the SD card root folder first.")
            return
        self._start_worker("preview", self._run_preview_upload, source)

    def _load_cloud_days(self):
        self._start_worker("load_days", self._run_load_cloud_days)

    def _start(self):
        if self.worker and self.worker.is_alive():
            return
        mode = self.mode.get()
        metadata_overwrite = self.metadata_overwrite.get()
        try:
            if mode == "redecode":
                selected = [day.name for day, selected_var in self.day_vars if selected_var.get()]
                if not selected:
                    raise ValueError("Load and check one or more days.")
                self._start_worker("redecode", self._run_redecode, selected, self._metadata_values(), metadata_overwrite)
                return
            if mode != self.review_mode:
                raise ValueError("Choose or preview a source before starting.")
            if mode == "upload":
                source = Path(self.sd_source.get()).expanduser()
                if not self.upload_preview or self.preview_source != str(source.resolve()):
                    raise ValueError("Preview the current SD card before uploading.")
                plan = self._review_plan()
                if not plan:
                    raise ValueError("There are no new recordings to upload.")
                self._start_worker("upload", self._run_upload, source, self.upload_preview, plan, metadata_overwrite)
            else:
                if not self.local_output.get().strip():
                    raise ValueError("Choose a local output folder.")
                plan = self._review_plan()
                if not plan:
                    raise ValueError("There are no recordings to decode.")
                self._start_worker("local decode", self._run_local_decode, list(plan), Path(self.local_output.get()), plan, metadata_overwrite)
        except (ValueError, OSError) as exc:
            messagebox.showerror("Review required", str(exc))

    def _start_worker(self, label: str, target, *args):
        if self.worker and self.worker.is_alive():
            return
        self.cancel_event.clear()
        self._worker_sharepoint_path = self.sharepoint_path.get().strip()
        # Freeze all form and mode controls while the worker uses their snapshot.
        self._disabled_controls = []
        def freeze(widget):
            for child in widget.winfo_children():
                if isinstance(child, (ttk.Entry, ttk.Button, ttk.Checkbutton, ttk.Radiobutton)):
                    self._disabled_controls.append((child, child.instate(["disabled"])))
                    child.state(["disabled"])
                freeze(child)
        freeze(self.root)
        for widget in (self.metadata_notes, self.metadata_extensions, self.metadata_sources):
            widget.configure(state="disabled")
        self.start_button.configure(state="disabled")
        self.preview_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.open_button.configure(state="disabled")
        self.open_target = ""
        self.progress_value.set(0)
        self.file_count.set("0 / 0 files")
        self._progress_buckets.clear()
        self.status.set("Working...")
        self._append(f"Starting {label}")
        self.worker = threading.Thread(target=target, args=args, daemon=True)
        self.worker.start()

    def _destination(self, settings):
        if not settings.configured_for_sharepoint or not settings.output_parent_sp_path:
            raise RuntimeError("SharePoint settings are incomplete in env/.env")
        client = GraphClient(settings, auth_message=lambda message: self.events.put(("auth", message)), cancelled=self.cancel_event.is_set)
        return SharePointDestination(client, settings)

    def _run_preview_upload(self, source: Path):
        try:
            settings = replace(load_settings(), output_parent_sp_path=self._worker_sharepoint_path)
            processor = Processor(settings, destination=self._destination(settings), progress=lambda event: self.events.put(("progress", event)), cancel=self.cancel_event)
            preview = processor.preview_upload_from_sd(source)
            self.events.put(("preview", preview))
            self.events.put(("recording_info", processor.inspect_recordings([item.source_path for item in preview.items], source.resolve())))
        except Exception as exc:
            self.events.put(("error", exc))

    def _run_local_review(self, inputs: list[Path]):
        try:
            processor = Processor(load_settings(), progress=lambda event: self.events.put(("progress", event)),
                                  cancel=self.cancel_event)
            files = mf4_inputs(inputs)
            self.events.put(("local_review", files))
            self.events.put(("recording_info", processor.inspect_recordings(files, processor._common_root(files))))
        except Exception as exc:
            self.events.put(("error", exc))

    def _run_speed_suggestions(self, path, duration, settings):
        try:
            processor = Processor(load_settings(), progress=lambda event: self.events.put(("progress", event)),
                                  cancel=self.cancel_event, decoded_cache=self.decoded_cache)
            ranges = processor.suggest_segments(path, duration, settings, Path(self.preview_cache_dir.name))
            self.events.put(("suggestions", (path, ranges)))
        except ValueError as exc:
            self.events.put(("suggestions_unavailable", str(exc)))
        except Exception as exc:
            self.events.put(("error", exc))

    def _run_upload(self, source: Path, preview: UploadPreview, plan, metadata_overwrite=False):
        try:
            settings = replace(load_settings(), output_parent_sp_path=self._worker_sharepoint_path)
            processor = Processor(settings, destination=self._destination(settings), progress=lambda event: self.events.put(("progress", event)), cancel=self.cancel_event,
                                  recording_plan=plan, metadata_overwrite=metadata_overwrite,
                                  decoded_cache=self.decoded_cache)
            summary = processor.upload_from_sd(source, preview)
            self.events.put(("done", summary))
        except Exception as exc:
            self.events.put(("error", exc))

    def _run_load_cloud_days(self):
        try:
            settings = replace(load_settings(), output_parent_sp_path=self._worker_sharepoint_path)
            processor = Processor(settings, destination=self._destination(settings), progress=lambda event: self.events.put(("progress", event)), cancel=self.cancel_event)
            self.events.put(("cloud_days", processor.list_cloud_days()))
        except Exception as exc:
            self.events.put(("error", exc))

    def _run_redecode(self, days: list[str], metadata_values=None, metadata_overwrite=False):
        try:
            settings = replace(load_settings(), output_parent_sp_path=self._worker_sharepoint_path)
            processor = Processor(settings, destination=self._destination(settings), progress=lambda event: self.events.put(("progress", event)), cancel=self.cancel_event,
                                  metadata_values=metadata_values, metadata_overwrite=metadata_overwrite)
            summary = processor.redecode_cloud_days(days)
            self.events.put(("done", summary))
        except Exception as exc:
            self.events.put(("error", exc))

    def _run_local_decode(self, inputs: list[Path], output_dir: Path, plan, metadata_overwrite=False):
        try:
            settings = load_settings()
            processor = Processor(settings, progress=lambda event: self.events.put(("progress", event)), cancel=self.cancel_event,
                                  recording_plan=plan, metadata_overwrite=metadata_overwrite,
                                  decoded_cache=self.decoded_cache)
            summary = processor.decode_local(inputs, output_dir)
            self.events.put(("local_output", str(output_dir.expanduser().resolve())))
            self.events.put(("done", summary))
        except Exception as exc:
            self.events.put(("error", exc))

    def _drain_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "progress":
                    self._handle_progress(payload)  # type: ignore[arg-type]
                elif kind == "preview":
                    self._handle_preview(payload)  # type: ignore[arg-type]
                elif kind == "local_review":
                    self._set_review("local", payload)
                elif kind == "recording_info":
                    self._update_recording_info(payload)
                    self.status.set("Review recordings and assign metadata before starting.")
                    self._set_idle()
                elif kind == "suggestions":
                    self._set_idle()
                    path, ranges = payload
                    if ranges:
                        self._show_segment_editor(path, ranges)
                    else:
                        messagebox.showinfo("No suggested runs", "Keep the original recording or enter ranges manually.")
                elif kind == "suggestions_unavailable":
                    self._set_idle()
                    messagebox.showinfo("Speed suggestions unavailable", str(payload) + "\n\nYou can enter ranges manually.")
                elif kind == "cloud_days":
                    self._handle_cloud_days(payload)  # type: ignore[arg-type]
                elif kind == "auth":
                    self._handle_auth(str(payload))
                elif kind == "done":
                    self._handle_done(payload)  # type: ignore[arg-type]
                elif kind == "local_output":
                    if payload:
                        self.open_target = Path(str(payload)).as_uri()
                elif kind == "error":
                    self.status.set("Cancelled." if self.cancel_event.is_set() or isinstance(payload, CancelledError) else f"Error: {payload}")
                    self._append(f"[error] {payload}")
                    self._set_idle()
                    self.root.bell()
        except queue.Empty:
            pass
        self.root.after(100, self._drain_events)

    def _handle_progress(self, event: ProgressEvent):
        self.status.set(event.message)
        if event.file_total:
            if event.file_index == 0:
                self.file_count.set(f"0 / {event.file_total} complete")
            elif event.stage == "file_complete":
                self.file_count.set(f"{event.file_index} / {event.file_total} complete")
            else:
                self.file_count.set(f"File {event.file_index} / {event.file_total}")
        self.progress_value.set(_overall_percent(event))
        if event.total:
            percent = min(100, event.current / event.total * 100)
            bucket = int(percent // 10)
            key = f"{event.stage}:{event.file}"
            if self._progress_buckets.get(key) != bucket:
                self._progress_buckets[key] = bucket
                self._append(f"[{event.stage}] {int(percent)}% {event.message}")
        else:
            self._append(f"[{event.stage}] {event.message}")

    def _handle_preview(self, preview: UploadPreview):
        self.upload_preview = preview
        self.preview_source = str(preview.source_root.resolve())
        lines = [f"{len(preview.items)} MF4 files found on {preview.source_root}",
                 f"{preview.upload_count} new recordings", "", *preview.notes, ""]
        for item in preview.items:
            status = "already uploaded" if item.raw_exists else "new"
            lines.append(f"{item.label}  [{status}]")
        self._set_preview("\n".join(lines))
        self._set_review("upload", [item.source_path for item in preview.items],
                         skipped=[item.source_path for item in preview.items if item.raw_exists],
                         device_ids={item.source_path: item.device_id for item in preview.items})

    def _handle_cloud_days(self, days: list[CloudDay]):
        self.cloud_days = days
        self.day_vars = []
        for child in self.days_frame.winfo_children():
            child.destroy()
        for day in days:
            selected = tk.BooleanVar(value=False)
            self.day_vars.append((day, selected))
            ttk.Checkbutton(self.days_frame, text=f"{day.name} ({day.raw_count} raw)", variable=selected).pack(
                anchor="w", fill="x", padx=6, pady=2
            )
        self.status.set(f"{len(days)} days loaded. Check one or more days to re-decode.")
        self._set_idle()

    def _handle_auth(self, message: str):
        url, code = _device_login_details(message)
        self.status.set("Microsoft sign-in is required. The login page has been opened in your browser.")
        self._append(f"\nMICROSOFT SIGN-IN\n{message}\n")
        if code:
            self.root.clipboard_clear()
            self.root.clipboard_append(code)
        webbrowser.open(url)
        detail = f"The code {code} has been copied to your clipboard. Paste it into the browser." if code else message
        messagebox.showinfo("Microsoft sign-in required", detail)

    def _handle_done(self, summary: RunSummary):
        if summary.root_url:
            self.open_target = summary.root_url
            self.status.set(f"Complete: {summary.uploaded} uploaded, {summary.skipped} skipped, {summary.failed} failed.")
        else:
            self.status.set(f"Complete: {summary.saved} saved locally, {summary.failed} failed.")
        self.progress_value.set(100)
        self.file_count.set(f"{summary.discovered} / {summary.discovered} complete")
        self._set_idle()
        if self.open_target:
            self.open_button.configure(state="normal")
        if summary.failed:
            messagebox.showwarning("Completed with errors", f"Some files failed. See the activity panel and debug log:\n{self.log_file}")

    def _set_idle(self):
        for control, was_disabled in getattr(self, "_disabled_controls", []):
            control.state(["disabled"] if was_disabled else ["!disabled"])
        self._disabled_controls = []
        self._sync_metadata_form()
        self.preview_button.configure(state="normal")
        self.cancel_button.configure(state="disabled")
        self._sync_mode()

    def _append(self, text: str):
        self.activity.configure(state="normal")
        self.activity.insert("end", text.rstrip() + "\n")
        self.activity.see("end")
        self.activity.configure(state="disabled")

    def _set_preview(self, text: str):
        self.preview_text.configure(state="normal")
        self.preview_text.delete("1.0", "end")
        self.preview_text.insert("end", text.rstrip() + "\n")
        self.preview_text.configure(state="disabled")

    def _open_destination(self):
        if self.open_target:
            webbrowser.open(self.open_target)


def main():
    try:
        from tkinterdnd2 import TkinterDnD

        root = TkinterDnD.Tk()
    except (ImportError, tk.TclError):
        root = tk.Tk()
    UploaderWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()