"""Tkinter recording review and segment editing."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from tkinter import messagebox, ttk
import tkinter as tk

from .metadata import new_session_id
from .segmentation import RecordingInfo, Selection, SpeedSettings, TimeRange
from .segmentation import assign_metadata, file_signature, validate_ranges


class RecordingReview:
    """Recording list and review controls shared by SD upload and local decode."""

    def _build_review(self, parent):
        self.review_mode = ""
        self.review_info = {}
        self.review_paths = []
        self.review_skipped = set()
        self.review_segments = {}
        self.review_metadata = {}
        self.review_rows = {}
        self.metadata_targets = []
        self.review_note = tk.StringVar(value="Choose a source to list recordings.")
        ttk.Label(parent, textvariable=self.review_note, wraplength=790).pack(anchor="w", pady=(0, 4))
        body = ttk.Frame(parent)
        body.pack(fill="both", expand=True)
        self.recordings = ttk.Treeview(body, columns=("date", "duration", "device", "metadata", "segments"),
                                       selectmode="extended", height=6)
        self.recordings.heading("#0", text="Recording")
        self.recordings.column("#0", width=260, minwidth=150)
        for key, label, width in (
            ("date", "Start time", 140), ("duration", "Seconds", 68), ("device", "Device", 100),
            ("metadata", "Metadata", 90), ("segments", "Segmentation", 115),
        ):
            self.recordings.heading(key, text=label)
            self.recordings.column(key, width=width, minwidth=55)
        self.recordings.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.recordings.yview)
        scroll.pack(side="right", fill="y")
        self.recordings.configure(yscrollcommand=scroll.set)
        self.recordings.bind("<Double-1>", lambda _event: self._edit_selected_metadata())
        actions = ttk.Frame(parent)
        actions.pack(fill="x", pady=(6, 0))
        for label, command in (
            ("Edit Metadata", self._edit_selected_metadata),
            ("Apply Metadata to Selected", self._edit_selected_metadata),
            ("Apply Metadata to All", self._edit_all_metadata),
            ("Preview Recording", self._preview_recording),
            ("Suggest Segments", self._ask_speed_settings),
            ("Edit Segments", self._edit_segments),
            ("Keep Original", self._keep_original),
        ):
            button = ttk.Button(actions, text=label, command=command)
            index = len(actions.winfo_children()) - 1
            button.grid(row=index // 4, column=index % 4, padx=(0, 5), pady=2, sticky="w")

    def _set_review(self, mode, files, *, skipped=(), device_ids=None):
        old_mode = self.review_mode
        self.review_mode = mode
        if old_mode != mode:
            self.review_metadata.clear()
            self.review_segments.clear()
            self.review_info.clear()
        paths = list(dict.fromkeys(files))
        if old_mode != mode or self.review_paths != paths:
            self.metadata_targets = []
            self.metadata_apply_button.state(["disabled"])
        self.review_paths = paths
        self.review_skipped = set(skipped)
        self.review_info = {path: self.review_info.get(path, RecordingInfo(device=(device_ids or {}).get(path, "")))
                            for path in self.review_paths}
        self.review_note.set(f"{len(self.review_paths)} recordings · {len(self.review_skipped)} already uploaded")
        self._render_review()
        self.details.select(self.recording_frame)

    def _update_recording_info(self, info):
        for path, current in info.items():
            previous = self.review_info.get(path)
            if previous and previous.signature and previous.signature != current.signature:
                self.review_segments.pop(path, None)
                self.review_metadata = {key: values for key, values in self.review_metadata.items() if key[0] != path}
            self.review_info[path] = current
        self._render_review()

    def _render_review(self):
        tree = self.recordings
        selected = {self.review_rows[item] for item in tree.selection() if item in self.review_rows}
        tree.delete(*tree.get_children())
        self.review_rows.clear()

        def add(path, bounds, parent, label, status):
            detail = self.review_info[path]
            start = detail.start.strftime("%Y-%m-%d %H:%M:%S") if detail.start else ""
            duration = bounds.end - bounds.start if bounds else detail.duration
            values = (start if not bounds else f"+{bounds.start:g} s",
                      "" if duration is None else f"{duration:.3f}", detail.device, status,
                      "Unreadable" if detail.error else bounds.method if bounds else
                      f"{len(self.review_segments.get(path, []))} segments" if path in self.review_segments else "Original")
            row = tree.insert(parent, "end", text=label, values=values, open=True)
            self.review_rows[row] = (path, bounds)
            if (path, bounds) in selected:
                tree.selection_add(row)
            return row

        for path in self.review_paths:
            segments = self.review_segments.get(path, [])
            status = ("Uploaded" if path in self.review_skipped else "See segments" if segments else
                      "Assigned" if (path, None) in self.review_metadata else "Required")
            parent = add(path, None, "", path.name + "  ·  " + path.parent.name, status)
            for index, bounds in enumerate(segments, 1):
                status = "Assigned" if (path, bounds) in self.review_metadata else "Required"
                add(path, bounds, parent, f"Segment {index:03d}  ·  {bounds.start:g}–{bounds.end:g} s", status)

    def _all_review_targets(self):
        return [(path, bounds) for path in self.review_paths if path not in self.review_skipped
                for bounds in self.review_segments.get(path, [None])]

    def _selected_rows(self):
        return [self.review_rows[row] for row in self.recordings.selection()]

    def _edit_selected_metadata(self):
        selected = self._selected_rows()
        targets = list(dict.fromkeys(
            (path, segment) for path, bounds in selected if path not in self.review_skipped
            for segment in ([bounds] if bounds else self.review_segments.get(path, [None]))
        ))
        self._edit_review_metadata(targets)

    def _edit_all_metadata(self):
        self._edit_review_metadata(self._all_review_targets())

    def _edit_review_metadata(self, targets):
        if self.worker and self.worker.is_alive():
            return
        if not targets:
            messagebox.showinfo("Select recordings", "Select one or more recordings awaiting processing.")
            return
        existing = self.review_metadata.get(targets[0])
        values = existing or {"session_id": new_session_id(), "session_date": date.today().isoformat(),
                              "spring_rate_unit": "N/mm", "time_reference": "UTC"}
        if not existing and self.review_info[targets[0][0]].start:
            values["session_date"] = self.review_info[targets[0][0]].start.date().isoformat()
        self.metadata_targets = targets
        self._load_metadata_form(values)
        self.metadata_target_label.set("Editing " + (targets[0][0].name if len(targets) == 1 else f"{len(targets)} recordings or segments"))
        self.metadata_apply_button.state(["!disabled"])
        self.details.select(self.metadata_frame)

    def _save_review_metadata(self):
        if not self.metadata_targets:
            return
        try:
            values = self._metadata_values()
        except ValueError as exc:
            messagebox.showerror("Check metadata", str(exc))
            return
        for key, values in zip(self.metadata_targets, assign_metadata(values, len(self.metadata_targets))):
            self.review_metadata[key] = values
        self.metadata_targets = []
        self.metadata_apply_button.state(["disabled"])
        self.metadata_target_label.set("Choose recordings to edit their metadata.")
        self._render_review()
        self.details.select(self.recording_frame)

    def _review_plan(self):
        if self.metadata_targets:
            raise ValueError("Save the open metadata form before starting.")
        plan = {}
        for path, bounds in self._all_review_targets():
            details = self.review_info[path]
            if details.signature is not None and file_signature(path) != details.signature:
                raise ValueError(f"{path} changed after review. Preview the source again.")
            metadata = self.review_metadata.get((path, bounds))
            if metadata is None:
                label = f" ({bounds.start:g}–{bounds.end:g} s)" if bounds else ""
                raise ValueError(f"Assign metadata to {path}{label}.")
            plan.setdefault(path, []).append(Selection(metadata, bounds))
        return plan

    def _one_review_path(self, *, editable=True):
        if self.worker and self.worker.is_alive():
            return None
        paths = {path for path, _ in self._selected_rows()}
        if len(paths) != 1:
            messagebox.showinfo("Select one recording", "Select a recording or one of its segments.")
            return None
        path = paths.pop()
        if editable and path in self.review_skipped:
            messagebox.showinfo("Already uploaded", "This recording has already been uploaded.")
            return None
        return path

    def _preview_recording(self):
        path = self._one_review_path(editable=False)
        if path:
            detail = self.review_info[path]
            if detail.error:
                messagebox.showerror("MF4 preview", f"{path}\n\n{detail.error}")
            else:
                duration = f"{detail.duration:.3f} s" if detail.duration is not None else "Unavailable"
                ranges = "\n".join(f"{item.start:g}–{item.end:g} s" for item in self.review_segments.get(path, []))
                messagebox.showinfo("MF4 preview", f"{path}\n\nStart: {detail.start}\nDuration: {duration}\nDevice: {detail.device}\n{ranges}")

    def _keep_original(self):
        path = self._one_review_path()
        if path:
            self._replace_review_segments(path, [])

    def _replace_review_segments(self, path, ranges):
        if ranges:
            self.review_segments[path] = ranges
        else:
            self.review_segments.pop(path, None)
        self.review_metadata = {key: value for key, value in self.review_metadata.items()
                                if key[0] != path or key[1] is None or key[1] in ranges}
        self.metadata_targets = []
        self.metadata_apply_button.state(["disabled"])
        self.metadata_target_label.set("Choose recordings to edit their metadata.")
        self._render_review()

    def _edit_segments(self):
        path = self._one_review_path()
        if path:
            self._show_segment_editor(path, self.review_segments.get(path, []))

    def _show_segment_editor(self, path, initial):
        info = self.review_info[path]
        if not info.duration:
            messagebox.showinfo("Timing unavailable", "This recording has no usable time range. It can be processed as an original.")
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Review segments")
        dialog.transient(self.root)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=f"{path.name}  ·  0–{info.duration:.3f} seconds from recording start").pack(anchor="w")
        ranges = list(initial)
        tree = ttk.Treeview(frame, columns=("start", "end", "method"), show="headings", selectmode="extended", height=7)
        for name in ("start", "end", "method"):
            tree.heading(name, text=name.title())
            tree.column(name, width=125)
        tree.pack(fill="both", expand=True, pady=6)
        fields = ttk.Frame(frame)
        fields.pack(fill="x")
        start_var, end_var = tk.StringVar(dialog), tk.StringVar(dialog)
        for label, value in (("Start (s)", start_var), ("End (s)", end_var)):
            ttk.Label(fields, text=label).pack(side="left", padx=(0, 4))
            ttk.Entry(fields, textvariable=value, width=14).pack(side="left", padx=(0, 10))

        def refresh():
            tree.delete(*tree.get_children())
            for i, bounds in enumerate(ranges):
                tree.insert("", "end", iid=str(i), values=(str(bounds.start), str(bounds.end), bounds.method))

        def select(_event=None):
            if len(tree.selection()) == 1:
                bounds = ranges[int(tree.selection()[0])]
                start_var.set(str(bounds.start))
                end_var.set(str(bounds.end))

        def change(action):
            indices = sorted(int(item) for item in tree.selection())
            try:
                if action == "add":
                    ranges.append(TimeRange(float(start_var.get()), float(end_var.get())))
                elif action == "update" and len(indices) == 1:
                    ranges[indices[0]] = TimeRange(float(start_var.get()), float(end_var.get()))
                elif action == "remove":
                    for index in reversed(indices):
                        ranges.pop(index)
                elif action == "merge" and len(indices) > 1:
                    chosen = [ranges[i] for i in indices]
                    for index in reversed(indices):
                        ranges.pop(index)
                    ranges.append(TimeRange(min(row.start for row in chosen), max(row.end for row in chosen)))
                elif action != "remove":
                    raise ValueError("Select the range or ranges you want to change.")
                refresh()
            except ValueError as exc:
                messagebox.showerror("Segment", str(exc), parent=dialog)

        def apply():
            try:
                reviewed = validate_ranges(ranges, info.duration)
            except ValueError as exc:
                messagebox.showerror("Check ranges", str(exc), parent=dialog)
                return
            self._replace_review_segments(path, reviewed)
            dialog.destroy()

        tree.bind("<<TreeviewSelect>>", select)
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=8)
        for label, action in (("Add", "add"), ("Update", "update"), ("Remove", "remove"), ("Merge Selected", "merge")):
            ttk.Button(row, text=label, command=lambda action=action: change(action)).pack(side="left", padx=(0, 5))
        ttk.Button(row, text="Cancel", command=dialog.destroy).pack(side="right")
        ttk.Button(row, text="Apply", command=apply).pack(side="right", padx=5)
        refresh()

    def _ask_speed_settings(self):
        path = self._one_review_path()
        if not path:
            return
        duration = self.review_info[path].duration
        if not duration:
            messagebox.showinfo("Timing unavailable", "A measurable recording duration is required.")
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Speed-based suggestions")
        dialog.transient(self.root)
        dialog.grab_set()
        defaults = SpeedSettings()
        fields = (
            ("threshold_mph", "Movement threshold (mph)"),
            ("stationary_seconds", "Minimum stationary time (s)"),
            ("movement_seconds", "Minimum movement span (s)"),
            ("pre_seconds", "Pre-run buffer (s)"), ("post_seconds", "Post-run buffer (s)"),
            ("max_gap_seconds", "Maximum sample gap (s)"),
        )
        values = {}
        for i, (key, label) in enumerate(fields):
            ttk.Label(dialog, text=label).grid(row=i, column=0, sticky="w", padx=10, pady=4)
            values[key] = tk.StringVar(dialog, value=str(getattr(defaults, key)))
            ttk.Entry(dialog, textvariable=values[key]).grid(row=i, column=1, padx=10, pady=4)

        def start():
            try:
                settings = SpeedSettings(**{key: float(value.get()) for key, value in values.items()})
            except ValueError as exc:
                messagebox.showerror("Speed settings", str(exc), parent=dialog)
                return
            dialog.destroy()
            self._start_worker("speed suggestions", self._run_speed_suggestions, path, duration, settings)

        ttk.Button(dialog, text="Suggest", command=start).grid(row=len(fields), columnspan=2, pady=8)