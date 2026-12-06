

from __future__ import annotations

import argparse
import json
import math
from datetime import date, datetime, timezone
from copy import deepcopy
from uuid import uuid4, uuid5, NAMESPACE_URL
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 2


def _text(value: Any, name: str, *, required: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be text")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{name} is required")
    return value


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    try:
        number = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be finite") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{name} must be finite and nonnegative")
    return number


def _timestamp(value: Any, name: str) -> None:
    value = _text(value, name, required=True)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} must be an ISO 8601 timestamp") from exc
    if parsed.utcoffset() is None:
        raise ValueError(f"{name} must include a timezone offset")


def sidecar_path(mf4_path: str | Path) -> Path:
    """Return RUN_001.json for RUN_001.mf4; the MF4 need not exist yet."""
    path = Path(mf4_path)
    if path.suffix.lower() != ".mf4":
        raise ValueError("Telemetry filename must end in .mf4")
    return path.with_suffix(".json")


def _build_legacy_metadata(
    mf4_path: str | Path,
    *,
    driver: str,
    track: str,
    purpose: str,
    rear_wing: str = "",
    front_wing: str = "",
    tire_pressure_psi: float | None = None,
    weather: str = "",
    notes: str = "",
    start_time: datetime | None = None,
    duration_seconds: float | None = None,
    device_id: str = "",
) -> dict[str, Any]:
    # Building metadata Python dictionary to be stored in JSON

    path = Path(mf4_path)
    sidecar_path(path)
    if start_time is not None and not isinstance(start_time, datetime):
        raise ValueError("start_time must be a datetime")
    result = {
        "schema_version": 1,
        "log_id": path.stem,
        "telemetry_file": path.name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "test": {
            "driver": _text(driver, "driver", required=True),
            "track": _text(track, "track", required=True),
            "purpose": _text(purpose, "purpose", required=True),
            "weather": _text(weather, "weather"),
        },
        "vehicle": {
            "rear_wing": _text(rear_wing, "rear_wing"),
            "front_wing": _text(front_wing, "front_wing"),
            "tire_pressure_psi": tire_pressure_psi,
        },
        "recording": {
            "start_time": start_time.isoformat() if start_time is not None else None,
            "duration_seconds": duration_seconds,
            "device_id": _text(device_id, "device_id"),
        },
        "notes": _text(notes, "notes"),
    }
    # Validating that the metadata has proper structure, required fields, timestamps, and JSON compatibility
    validate_metadata(result)
    return result


def _validate_legacy_metadata(metadata: Any) -> None:
    # Raises a ValueError if data inputs are invalid
    if not isinstance(metadata, dict):
        raise ValueError("Metadata must be a JSON object")
    if type(metadata.get("schema_version")) is not int or metadata["schema_version"] != 1:
        raise ValueError("schema_version must be 1")
    filename = _text(metadata.get("telemetry_file"), "telemetry_file", required=True)
    if "/" in filename or "\\" in filename:
        raise ValueError("telemetry_file must be a filename without directories")
    sidecar_path(filename)
    if metadata.get("log_id") != Path(filename).stem:
        raise ValueError("log_id must match the telemetry filename stem")
    _timestamp(metadata.get("created_at"), "created_at")
    for section in ("test", "vehicle", "recording"):
        if not isinstance(metadata.get(section), dict):
            raise ValueError(f"{section} must be an object")
    for name in ("driver", "track", "purpose"):
        _text(metadata["test"].get(name), f"test.{name}", required=True)
    _text(metadata["test"].get("weather"), "test.weather")
    for name in ("rear_wing", "front_wing"):
        _text(metadata["vehicle"].get(name), f"vehicle.{name}")
    _text(metadata.get("notes"), "notes")
    recording = metadata["recording"]
    _text(recording.get("device_id"), "recording.device_id")
    if recording.get("start_time") is not None:
        _timestamp(recording["start_time"], "recording.start_time")
    for section, field in (("vehicle", "tire_pressure_psi"), ("recording", "duration_seconds")):
        if field not in metadata[section]:
            raise ValueError(f"{section}.{field} is missing (use null if unknown)")
        if metadata[section][field] is not None:
            _number(metadata[section][field], f"{section}.{field}")
    try:
        json.dumps(metadata, allow_nan=False)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Metadata must contain JSON-compatible, finite values") from exc



def new_session_id() -> str:
    return f"TEST_{datetime.now().astimezone():%Y%m%d}_{uuid4().hex[:12]}"


def build_metadata(
    mf4_path: str | Path, *, driver: str, track: str, purpose: str,
    rear_wing: str = "", front_wing: str = "", tire_pressure_psi: float | None = None,
    weather: str = "", notes: str = "", start_time: datetime | None = None,
    duration_seconds: float | None = None, device_id: str = "",
    session_id: str = "", session_date: str = "", aero_package: str = "",
    temperature_f: float | None = None, track_condition: str = "",
    front_spring_rate: float | None = None, rear_spring_rate: float | None = None,
    spring_rate_unit: str = "N/mm", time_reference: str = "UTC",
    extensions: dict[str, Any] | None = None,
    data_sources: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a v2 sidecar. Extra sources are references, not files to upload."""
    legacy = _build_legacy_metadata(
        mf4_path, driver=driver, track=track, purpose=purpose, rear_wing=rear_wing,
        front_wing=front_wing, tire_pressure_psi=tire_pressure_psi, weather=weather,
        notes=notes, start_time=start_time, duration_seconds=duration_seconds, device_id=device_id)
    sid = _text(session_id, "session_id") or new_session_id()
    filename = Path(mf4_path).name
    recording_id = "CAN_" + uuid5(NAMESPACE_URL, sid + "/" + filename).hex
    result = {
        "schema_version": SCHEMA_VERSION, "session_id": sid,
        "recording_id": recording_id, "created_at": legacy["created_at"],
        "session": {"driver": legacy["test"]["driver"],
                    "date": session_date or (start_time or datetime.now().astimezone()).date().isoformat(),
                    "location": legacy["test"]["track"], "test_type": legacy["test"]["purpose"]},
        "vehicle": {**legacy["vehicle"], "aero_package": aero_package},
        "environment": {"weather": weather, "temperature_f": temperature_f,
                        "track_condition": track_condition},
        "time_reference": time_reference,
        "data_sources": [{"recording_id": recording_id, "type": "can_telemetry",
                          "format": "mf4", "file": filename, **legacy["recording"]}],
        "notes": notes,
    }
    if front_spring_rate is not None or rear_spring_rate is not None:
        result["vehicle"]["suspension"] = {
            "front_spring_rate": front_spring_rate, "rear_spring_rate": rear_spring_rate,
            "spring_rate_unit": spring_rate_unit}
    if isinstance(extensions, dict) and isinstance(extensions.get("environment"), dict) and "temperature_c" in extensions["environment"]:
        raise ValueError("New metadata uses temperature_f; enter Fahrenheit in the temperature field")
    if extensions is not None:
        if not isinstance(extensions, dict):
            raise ValueError("Extensions must be a JSON object")
        def merge(target, extra, prefix):
            for key, value in extra.items():
                if key in target:
                    if isinstance(target[key], dict) and isinstance(value, dict):
                        merge(target[key], value, prefix + key + ".")
                    else:
                        raise ValueError(f"Use the form field for {prefix}{key}; extensions cannot replace it")
                else:
                    target[key] = deepcopy(value)
        merge(result, extensions, "")
    if data_sources is not None:
        if not isinstance(data_sources, list):
            raise ValueError("Additional data sources must be a JSON array")
        result["data_sources"].extend(deepcopy(data_sources))
    validate_metadata(result)
    return result


def validate_metadata(metadata: Any) -> None:
    """Read v1 unchanged; validate v2 known fields while preserving extensions."""
    if not isinstance(metadata, dict):
        raise ValueError("Metadata must be a JSON object")
    version = metadata.get("schema_version")
    if type(version) is not int or version not in (1, 2):
        raise ValueError("Supported schema versions are 1 and 2")
    if version == 1:
        _validate_legacy_metadata(metadata)
        return
    _text(metadata.get("session_id"), "session_id", required=True)
    session = metadata.get("session")
    if not isinstance(session, dict):
        raise ValueError("session must be an object")
    for field in ("driver", "location", "test_type"):
        _text(session.get(field), "session." + field, required=True)
    value = _text(session.get("date"), "session.date", required=True)
    try:
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError()
    except ValueError as exc:
        raise ValueError("session.date must use YYYY-MM-DD") from exc
    for section in ("vehicle", "environment"):
        if not isinstance(metadata.get(section, {}), dict):
            raise ValueError(f"{section} must be an object")
    vehicle = metadata.get("vehicle", {})
    if vehicle.get("tire_pressure_psi") is not None:
        _number(vehicle["tire_pressure_psi"], "vehicle.tire_pressure_psi")
    suspension = vehicle.get("suspension", {})
    if not isinstance(suspension, dict):
        raise ValueError("vehicle.suspension must be an object")
    for field in ("front_spring_rate", "rear_spring_rate"):
        if suspension.get(field) is not None:
            _number(suspension[field], "vehicle.suspension." + field)
            if suspension.get("spring_rate_unit") not in ("N/mm", "lb/in"):
                raise ValueError("Spring rate unit must be N/mm or lb/in")
    # Old sidecars retain their explicit Celsius field; new builders write Fahrenheit.
    for field in ("temperature_f", "temperature_c"):
        temperature = metadata.get("environment", {}).get(field)
        if temperature is not None:
            if isinstance(temperature, bool) or not isinstance(temperature, (int, float)) or not math.isfinite(temperature):
                raise ValueError(f"{field} must be a finite number")
    if "created_at" in metadata:
        _timestamp(metadata["created_at"], "created_at")
    if "time_reference" in metadata:
        _text(metadata["time_reference"], "time_reference", required=True)
    sources = metadata.get("data_sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("data_sources must be a nonempty array")
    ids = set()
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError("Each data source must be an object")
        for field in ("recording_id", "type", "format", "file"):
            _text(source.get(field), "data_sources." + field, required=True)
        if source["recording_id"] in ids:
            raise ValueError("Each data source must have a unique recording_id")
        ids.add(source["recording_id"])
        if "/" in source["file"] or "\\" in source["file"]:
            raise ValueError("Data source file must be a filename without directories")
        if Path(source["file"]).suffix.lower().lstrip(".") != source["format"].lower():
            raise ValueError("Data source format must match its file extension")
        if source.get("start_time") is not None:
            _timestamp(source["start_time"], "data_sources.start_time")
        if source.get("duration_seconds") is not None:
            _number(source["duration_seconds"], "data_sources.duration_seconds")
    if "recording_id" in metadata and metadata["recording_id"] not in ids:
        raise ValueError("recording_id must identify a data source")
    try:
        json.dumps(metadata, allow_nan=False)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Metadata must contain JSON-compatible, finite values") from exc


def save_metadata(
    metadata: dict[str, Any], mf4_path: str | Path, *, overwrite: bool = False
) -> Path:
    """Write beside the MF4 and return its JSON path. Refuse overwrite by default.

    The parent folder must already exist. The MF4 itself may be created later by
    the uploader. Serialization and validation finish before opening the output.
    """
    validate_metadata(metadata)
    path = Path(mf4_path)
    output = sidecar_path(path)
    if metadata["schema_version"] == 1:
        matches = metadata["telemetry_file"] == path.name
    else:
        matches = any(source["file"] == path.name and source["type"] == "can_telemetry"
                      and source["recording_id"] == metadata.get("recording_id")
                      for source in metadata["data_sources"])
    if not matches:
        raise ValueError("Metadata telemetry_file does not match the target MF4")
    payload = json.dumps(metadata, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    with output.open("w" if overwrite else "x", encoding="utf-8") as handle:
        handle.write(payload)
    return output


def load_metadata(json_path: str | Path) -> dict[str, Any]:
    """Read and validate a metadata JSON file."""
    with Path(json_path).open(encoding="utf-8") as handle:
        metadata = json.load(handle)
    validate_metadata(metadata)
    return metadata


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create an FSAE metadata JSON file beside an MF4.")
    parser.add_argument("mf4", type=Path, help="Existing MF4 file")
    for name in ("driver", "track", "purpose"):
        parser.add_argument(f"--{name}", required=True)
    for name in ("rear-wing", "front-wing", "weather", "notes"):
        parser.add_argument(f"--{name}", default="")
    parser.add_argument("--tire-pressure-psi", type=float)
    parser.add_argument("--session-id", default="", help="Reuse this ID to link recordings from one test")
    parser.add_argument("--session-date", default="", help="Test date as YYYY-MM-DD")
    parser.add_argument("--overwrite", action="store_true", help="Replace an existing sidecar")
    args = parser.parse_args(argv)
    try:
        if not args.mf4.is_file():
            raise ValueError(f"MF4 file does not exist: {args.mf4}")
        metadata = build_metadata(
            args.mf4, driver=args.driver, track=args.track, purpose=args.purpose,
            rear_wing=args.rear_wing, front_wing=args.front_wing,
            tire_pressure_psi=args.tire_pressure_psi, weather=args.weather, notes=args.notes,
            session_id=args.session_id, session_date=args.session_date,
        )
        output = save_metadata(metadata, args.mf4, overwrite=args.overwrite)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    print(f"Saved metadata: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
