#!/usr/bin/env python3
"""Codex-auth image generation with free local reference images.

This CLI calls the Codex Responses hosted-tool route through the OpenAI SDK by
default using the local Codex auth snapshot in `~/.codex/auth.json`. The optional
`--low-memory` mode uses the Python standard library for Responses. The Codex
Image API generation and edit endpoints remain available through
`--transport image-api`. Generated images are saved under
`~/.codex/generated_images_free_reference/<YYYY-MM-DD>/` using the configured
UTC offset or the runtime's local date by default. If the dated directory cannot
be created, the undated parent directory is used.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import json
import mimetypes
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib import error, request
from uuid import uuid4


CODEX_IMAGE_API_BASE_URL = "https://chatgpt.com/backend-api/codex"
CODEX_IMAGE_GENERATIONS_URL = f"{CODEX_IMAGE_API_BASE_URL}/images/generations"
CODEX_IMAGE_EDITS_URL = f"{CODEX_IMAGE_API_BASE_URL}/images/edits"
CODEX_RESPONSES_URL = f"{CODEX_IMAGE_API_BASE_URL}/responses"
DEFAULT_OUTPUT_FORMAT = "png"
DEFAULT_PARTIAL_JPEG_QUALITY = 90
DEFAULT_PARTIAL_BACKGROUND = "white"
DEFAULT_BETA_HEADER = "responses=2025-06-21"
DEFAULT_REQUEST_TIMEOUT_SECONDS = 600
HELP_FORMATTER_WIDTH = 120
FINAL_IMAGE_KEYS = {"result", "image", "b64_json"}
IMAGE_PAYLOAD_KEYS = FINAL_IMAGE_KEYS | {"partial_image_b64", "image_url"}
ALLOWED_ACTIONS = {"generate", "edit", "auto"}
ALLOWED_BACKGROUNDS = {"transparent", "opaque", "auto"}
ALLOWED_INPUT_FIDELITIES = {"high", "low"}
ALLOWED_MODERATIONS = {"auto", "low"}
ALLOWED_OUTPUT_FORMATS = {"png", "webp", "jpeg"}
ALLOWED_QUALITIES = {"low", "medium", "high", "auto"}
ALLOWED_TRANSPORTS = {"image-api", "responses", "responses-raw"}
RESPONSES_TRANSPORTS = {"responses", "responses-raw"}
DEPRECATED_TRANSPORTS = {"responses-raw"}
DEFAULT_TRANSPORT = "responses"
UNSUPPORTED_INPUT_FIDELITY_IMAGE_MODELS = {"gpt-image-1-mini"}
GPT_IMAGE_2_PREFIX = "gpt-image-2"
GPT_IMAGE_2_MIN_PIXELS = 655_360
GPT_IMAGE_2_MAX_PIXELS = 8_294_400
GPT_IMAGE_2_MAX_EDGE = 3840
GPT_IMAGE_2_MAX_RATIO = 3.0
CLI_LOG_FORMATS = {"responses-event", "image-jsonl"}
IMAGE_DECODE_CHUNK_SIZE = 64 * 1024


@dataclass
class RequestConfig:
    prompt: str | None
    prompt_file: str | None
    reference: list[str]
    name: str | None
    copy_to: str | None
    force: bool
    transport: str
    model: str | None
    reasoning_effort: str | None
    image_model: str | None
    output_format: str
    size: str | None
    quality: str | None
    background: str | None
    output_compression: int | None
    moderation: str | None
    action: str | None
    partial_images: int | None
    timeout: float
    timezone: str | None
    input_fidelity: str | None
    mask: str | None
    instructions: str | None
    auth_json: str | None
    hide_response_details: bool
    verbose: bool
    dry_run: bool
    low_memory: bool = False
    partial_output_format: str | None = None
    partial_output_compression: int | None = None
    partial_background: str | None = None
    local_output_compression: int | None = None

    @classmethod
    def from_namespace(cls, args: argparse.Namespace) -> "RequestConfig":
        return cls(
            prompt=args.prompt,
            prompt_file=args.prompt_file,
            reference=list(args.reference or []),
            name=args.name,
            copy_to=args.copy_to,
            force=args.force,
            transport=args.transport,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            image_model=args.image_model,
            output_format=args.output_format,
            size=args.size,
            quality=args.quality,
            background=args.background,
            output_compression=args.request_output_compression,
            moderation=args.moderation,
            action=args.action,
            partial_images=args.partial_images,
            timeout=args.timeout,
            timezone=args.timezone,
            input_fidelity=args.input_fidelity,
            mask=args.mask,
            instructions=args.instructions,
            auth_json=args.auth_json,
            hide_response_details=args.hide_response_details,
            verbose=args.verbose,
            dry_run=args.dry_run,
            low_memory=args.low_memory,
            partial_output_format=args.partial_output_format,
            partial_output_compression=args.partial_output_compression,
            partial_background=args.partial_background,
            local_output_compression=args.local_output_compression,
        )

    @property
    def effective_image_model(self) -> str | None:
        return self.image_model or self.model

    @property
    def timeout_seconds(self) -> float:
        return self.timeout

    @property
    def uses_image_edit_endpoint(self) -> bool:
        return bool(self.reference or self.mask or self.action == "edit")

    @property
    def uses_responses_transport(self) -> bool:
        return self.transport in RESPONSES_TRANSPORTS

    @property
    def save_partials(self) -> bool:
        return bool(self.partial_images)

    @property
    def show_response_details(self) -> bool:
        return not self.hide_response_details


@dataclass
class LogContext:
    path: Path | None = None
    format: str | None = None
    active_handle: Any = None


@dataclass
class RunContext:
    output_path: Path
    log_path: Path
    token: str
    account_id: str | None
    timeout_seconds: float
    started: float
    invocation: dict[str, Any]
    inputs: dict[str, Any]


class ExecutionMetadata:
    @staticmethod
    def resolved_path(value: str, cwd: Path) -> str:
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = cwd / path
        return str(path.resolve())

    @staticmethod
    def command_text(argv: list[str]) -> str:
        if os.name == "nt":
            return subprocess.list2cmdline(argv)
        return shlex.join(argv)

    @classmethod
    def build(cls, argv: list[str], config: RequestConfig) -> tuple[dict[str, Any], dict[str, Any]]:
        cwd = Path.cwd().resolve()
        command_argv = [sys.executable, str(Path(__file__).resolve()), *argv]
        invocation = {
            "cwd": str(cwd),
            "command": cls.command_text(command_argv),
            "argv": command_argv,
        }
        inputs = {
            "references": [
                {
                    "index": index,
                    "path": path,
                    "resolved_path": cls.resolved_path(path, cwd),
                }
                for index, path in enumerate(config.reference, start=1)
            ],
            "mask": (
                {
                    "path": config.mask,
                    "resolved_path": cls.resolved_path(config.mask, cwd),
                }
                if config.mask
                else None
            ),
        }
        return invocation, inputs


class Redaction:
    @staticmethod
    def to_plain_data(value: Any) -> Any:
        if hasattr(value, "to_dict"):
            return value.to_dict()
        if hasattr(value, "model_dump"):
            return value.model_dump()
        if isinstance(value, dict):
            return value
        if isinstance(value, list):
            return [Redaction.to_plain_data(item) for item in value]
        return value

    @staticmethod
    def looks_like_image_base64(value: Any) -> bool:
        return isinstance(value, str) and len(value) > 1000 and not value.startswith("data:")

    @staticmethod
    def scan_final_image_base64(value: Any) -> str | None:
        if isinstance(value, dict):
            for key, nested in value.items():
                if key == "partial_image_b64":
                    continue
                if key in FINAL_IMAGE_KEYS and Redaction.looks_like_image_base64(nested):
                    return nested
                found = Redaction.scan_final_image_base64(nested)
                if found:
                    return found
        elif isinstance(value, list):
            for nested in value:
                found = Redaction.scan_final_image_base64(nested)
                if found:
                    return found
        return None

    @staticmethod
    def responses_stream_item(value: Any) -> Any:
        if isinstance(value, dict):
            redacted = {}
            for key, nested in value.items():
                if key in IMAGE_PAYLOAD_KEYS and isinstance(nested, str):
                    redacted[key] = f"<redacted {len(nested)} chars>"
                else:
                    redacted[key] = Redaction.responses_stream_item(nested)
            return redacted
        if isinstance(value, list):
            return [Redaction.responses_stream_item(item) for item in value]
        return value

    @staticmethod
    def image_api_log(value: Any) -> Any:
        plain = Redaction.to_plain_data(value)
        if isinstance(plain, dict):
            redacted = {}
            for key, nested in plain.items():
                if key in IMAGE_PAYLOAD_KEYS and isinstance(nested, str):
                    redacted[key] = f"<redacted {len(nested)} chars>"
                else:
                    redacted[key] = Redaction.image_api_log(nested)
            return redacted
        if isinstance(plain, list):
            return [Redaction.image_api_log(item) for item in plain]
        return plain

    @staticmethod
    def responses_preview(payload: dict[str, Any]) -> dict[str, Any]:
        preview = dict(payload)
        preview["input"] = [
            {
                "role": "user",
                "content": [
                    {
                        **item,
                        "image_url": "data:<redacted>"
                        if item.get("type") == "input_image"
                        else item.get("image_url"),
                    }
                    if item.get("type") == "input_image"
                    else item
                    for item in payload["input"][0]["content"]
                ],
            }
        ]
        preview_tools = []
        for tool in payload.get("tools", []):
            redacted_tool = dict(tool)
            if "input_image_mask" in redacted_tool:
                redacted_tool["input_image_mask"] = {"image_url": "data:<redacted>"}
            preview_tools.append(redacted_tool)
        preview["tools"] = preview_tools
        return preview

    @staticmethod
    def image_api_preview(config: RequestConfig, options: dict[str, Any]) -> dict[str, Any]:
        preview = dict(options)
        if config.uses_image_edit_endpoint:
            preview["images"] = [str(Path(path)) for path in config.reference]
            if config.mask:
                preview["mask"] = str(Path(config.mask))
        return preview

    @staticmethod
    def compact_json(value: Any, *, limit: int = 2000) -> str:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if len(text) > limit:
            return text[:limit] + "..."
        return text

    @staticmethod
    def format_stream_failure(
        message: str,
        *,
        log_path: Path | None = None,
        last_item: Any = None,
        output_item_done: Any = None,
        show_response_details: bool = True,
    ) -> str:
        details = [message]
        if log_path:
            details.append(f"Log: {log_path}")
        if show_response_details and output_item_done is not None:
            redacted = Redaction.responses_stream_item(Redaction.to_plain_data(output_item_done))
            details.append(f"Output item done: {Redaction.compact_json(redacted)}")
        if show_response_details and last_item is not None:
            redacted = Redaction.responses_stream_item(Redaction.to_plain_data(last_item))
            details.append(f"Last event: {Redaction.compact_json(redacted)}")
        return " ".join(details)

    @staticmethod
    def sdk_exception_details(exc: Exception) -> dict[str, Any]:
        details: dict[str, Any] = {"error": str(exc)}
        status_code = getattr(exc, "status_code", None)
        if status_code is not None:
            details["status_code"] = status_code
        request_id = getattr(exc, "request_id", None)
        if request_id:
            details["request_id"] = request_id
        body = getattr(exc, "body", None)
        if body is not None:
            details["body"] = Redaction.to_plain_data(body)
        response = getattr(exc, "response", None)
        if response is not None:
            response_status = getattr(response, "status_code", None)
            if response_status is not None and "status_code" not in details:
                details["status_code"] = response_status
            response_text = getattr(response, "text", None)
            if response_text:
                details["response_text"] = response_text[:4000]
        return details


class Logging:
    def __init__(self, context: LogContext | None = None) -> None:
        self.context = context or LogContext()

    @staticmethod
    def utc_timestamp() -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    @staticmethod
    def responses_event_type(item: Any) -> str:
        if isinstance(item, dict):
            event_type = item.get("type")
            if isinstance(event_type, str) and event_type:
                return event_type
        return "response.sdk_event"

    @staticmethod
    def write_responses_log_event(log_handle: Any, event_type: str, data: Any) -> None:
        redacted = Redaction.responses_stream_item(Redaction.to_plain_data(data))
        log_handle.write(f"event: {event_type}\n")
        log_handle.write(f"logged_at: {Logging.utc_timestamp()}\n")
        log_handle.write("data: " + json.dumps(redacted, ensure_ascii=False) + "\n\n")

    @staticmethod
    def write_image_api_log_event(log_handle: Any, event_type: str, data: Any) -> None:
        record = {
            "logged_at": Logging.utc_timestamp(),
            "event": event_type,
            "data": Redaction.image_api_log(Redaction.to_plain_data(data)),
        }
        log_handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def configure(
        self,
        log_path: Path | None,
        log_format: str | None,
    ) -> None:
        if log_format is not None and log_format not in CLI_LOG_FORMATS:
            raise ValueError(f"Unknown CLI log format: {log_format}")
        self.context.path = log_path
        self.context.format = log_format

    def set_active_handle(self, log_handle: Any) -> None:
        self.context.active_handle = log_handle

    def die(self, message: str) -> None:
        self.log_cli_message("error", message)
        print(f"Error: {message}", file=sys.stderr)
        raise SystemExit(1)

    def info(self, message: str) -> None:
        self.log_cli_message("info", message)
        print(message)

    def debug(self, message: str, *, verbose: bool) -> None:
        self.log_cli_message("debug", message)
        if verbose:
            print(message)

    def log_cli_message(self, level: str, message: str) -> None:
        if not self.context.path or not self.context.format:
            return
        try:
            self.context.path.parent.mkdir(parents=True, exist_ok=True)
            if self.context.format == "responses-event":
                if self.context.active_handle is not None:
                    self.write_responses_log_event(
                        self.context.active_handle,
                        f"codex_image_gen.{level}",
                        {"level": level, "message": message},
                    )
                    self.context.active_handle.flush()
                else:
                    with self.context.path.open("a", encoding="utf-8") as log_handle:
                        self.write_responses_log_event(
                            log_handle,
                            f"codex_image_gen.{level}",
                            {"level": level, "message": message},
                        )
            elif self.context.format == "image-jsonl":
                if self.context.active_handle is not None:
                    self.write_image_api_log_event(
                        self.context.active_handle,
                        f"codex_image_gen.{level}",
                        {"level": level, "message": message},
                    )
                    self.context.active_handle.flush()
                else:
                    with self.context.path.open("a", encoding="utf-8") as log_handle:
                        self.write_image_api_log_event(
                            log_handle,
                            f"codex_image_gen.{level}",
                            {"level": level, "message": message},
                        )
        except Exception:
            return

    def start_info(
        self,
        *,
        endpoint: str,
        transport: str,
        final_path: Path,
        invocation: dict[str, Any],
        inputs: dict[str, Any],
        request_payload: dict[str, Any],
        timeout_seconds: float,
        client: str | None = None,
    ) -> dict[str, Any]:
        info: dict[str, Any] = {
            "type": "codex_image_gen.start",
            "started_at": self.utc_timestamp(),
            "endpoint": endpoint,
            "transport": transport,
            "output": str(final_path),
            "timeout_seconds": timeout_seconds,
            "invocation": invocation,
            "inputs": inputs,
            "request": request_payload,
        }
        if client:
            info["client"] = client
        return info

    def write_responses_sdk_log_item(self, log_handle: Any, item: Any) -> None:
        plain = Redaction.to_plain_data(item)
        self.write_responses_log_event(log_handle, self.responses_event_type(plain), plain)

    def write_responses_failure_log(
        self,
        log_path: Path | None,
        event_type: str,
        details: dict[str, Any],
    ) -> None:
        if not log_path:
            return
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as log_handle:
            self.write_responses_log_event(log_handle, event_type, details)

    def append_image_api_log_event(
        self,
        log_path: Path,
        event_type: str,
        data: Any,
    ) -> None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as log_handle:
            self.write_image_api_log_event(log_handle, event_type, data)

    def write_image_api_response_log(self, log_path: Path, response: Any, *, status: str) -> None:
        self.append_image_api_log_event(
            log_path,
            "image_api.response",
            {"status": status, "response": response},
        )

    def write_image_api_failure_log(
        self,
        log_path: Path,
        *,
        status_code: int | None = None,
        response_text: str | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        response: dict[str, Any] = {}
        if status_code is not None:
            response["status_code"] = status_code
        if response_text is not None:
            response["text"] = response_text[:4000]
        if error_message is not None:
            response["error"] = error_message
        self.write_image_api_response_log(log_path, response, status="failed")
        return response

    def write_image_api_start_log(
        self,
        log_path: Path,
        start_info: dict[str, Any],
    ) -> None:
        self.append_image_api_log_event(log_path, "codex_image_gen.start", start_info)


class Paths:
    @staticmethod
    def codex_home() -> Path | None:
        value = os.environ.get("CODEX_HOME")
        if not value:
            return None
        return Path(value).expanduser()

    @staticmethod
    def auth_path(auth_json: str | None, logger: Logging) -> Path:
        if auth_json:
            auth_path = Path(auth_json).expanduser()
            if auth_path.exists():
                return auth_path
            logger.die(f"Codex auth file not found: {auth_path}")

        codex_home = Paths.codex_home()
        candidates = []
        if codex_home:
            candidates.append(codex_home / "auth.json")
        candidates.append(Path.home() / ".codex" / "auth.json")

        for candidate in candidates:
            if candidate.exists():
                return candidate
        checked = ", ".join(str(candidate) for candidate in candidates)
        logger.die(f"Codex auth file not found. Checked: {checked}")

    @staticmethod
    def output_root(auth_json: str | None) -> Path:
        if auth_json:
            return Path(auth_json).expanduser().parent
        codex_home = Paths.codex_home()
        if codex_home:
            return codex_home
        return Path.home() / ".codex"

    @staticmethod
    def parse_timezone_offset(value: str) -> timedelta:
        match = re.fullmatch(r"([+-]?)([0-9]{1,2})(?::([0-9]{2}))?", value)
        if match is None:
            raise ValueError(value)
        hours = int(match.group(2))
        minutes = int(match.group(3) or 0)
        if minutes >= 60:
            raise ValueError(value)
        total_minutes = hours * 60 + minutes
        if match.group(1) == "-":
            total_minutes = -total_minutes
        if total_minutes < -12 * 60 or total_minutes > 14 * 60:
            raise ValueError(value)
        return timedelta(minutes=total_minutes)

    @staticmethod
    def output_date(timezone_offset: str | None) -> date:
        if timezone_offset is None:
            return date.today()
        output_timezone = timezone(Paths.parse_timezone_offset(timezone_offset))
        return datetime.now(output_timezone).date()

    @staticmethod
    def output_dir(auth_json: str | None, timezone_offset: str | None = None) -> Path:
        base_output_dir = Paths.output_root(auth_json) / "generated_images_free_reference"
        base_output_dir.mkdir(parents=True, exist_ok=True)
        dated_output_dir = base_output_dir / Paths.output_date(timezone_offset).isoformat()
        try:
            dated_output_dir.mkdir(exist_ok=True)
        except OSError:
            return base_output_dir
        return dated_output_dir

    @staticmethod
    def slugify(value: str) -> str:
        keep = []
        last_dash = False
        for char in value:
            if char.isalnum():
                keep.append(char)
                last_dash = False
            elif not last_dash:
                keep.append("-")
                last_dash = True
        slug = "".join(keep).strip("-")
        return slug[:72] or "image"
    
    @staticmethod
    def resolve_output_name(name: str | None, copy_to: str | None, prompt: str) -> str:
        if name:
            return name
        if copy_to:
            copy_target = Path(copy_to)
            if not (copy_target.exists() and copy_target.is_dir()):
                return copy_target.stem
        return prompt
    
    @staticmethod
    def output_path(
        name: str | None,
        output_format: str,
        auth_json: str | None,
        timezone_offset: str | None = None,
    ) -> Path:
        suffix = output_format.lower().lstrip(".") or DEFAULT_OUTPUT_FORMAT
        stem = f"{uuid4()}-{Paths.slugify(name or 'image')}"
        return Paths.output_dir(auth_json, timezone_offset) / f"{stem}.{suffix}"

    @staticmethod
    def log_path(final_path: Path) -> Path:
        return final_path.with_suffix(f"{final_path.suffix}.log")

    @staticmethod
    def read_codex_auth(auth_json: str | None, logger: Logging) -> tuple[str, str | None]:
        auth_path = Paths.auth_path(auth_json, logger)
        if not auth_path.exists():
            logger.die(f"Codex auth file not found: {auth_path}")
        try:
            auth = json.loads(auth_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            logger.die(f"Could not parse Codex auth file: {exc}")
        tokens = auth.get("tokens") or {}
        token = tokens.get("access_token")
        if not token:
            logger.die("Codex access_token not found in auth.json.")
        account_id = auth.get("last_active_account_id") or tokens.get("account_id")
        return token, account_id

    @staticmethod
    def data_url(path: Path, logger: Logging) -> str:
        if not path.exists():
            logger.die(f"Reference image not found: {path}")
        if not path.is_file():
            logger.die(f"Reference image is not a file: {path}")
        mime = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if not mime.startswith("image/"):
            logger.die(f"Reference file is not recognized as an image: {path}")
        return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii")


class CodexModels:
    @staticmethod
    def cache_path(auth_json: str | None) -> Path:
        return Paths.output_root(auth_json) / "models_cache.json"
    
    @staticmethod
    def priority(entry: dict[str, Any], index: int) -> tuple[int, int]:
        value = entry.get("priority")
        if isinstance(value, int) and not isinstance(value, bool):
            return value, index
        return sys.maxsize, index
    
    @classmethod
    def resolve(cls, requested_model: str | None, auth_json: str | None, logger: Logging) -> str:
        if requested_model:
            return requested_model
        
        cache_path = cls.cache_path(auth_json)
        if not cache_path.exists():
            logger.die(
                f"Codex model cache not found: {cache_path}. "
                "Pass --model or run Codex to refresh its model catalog."
            )
        try:
            catalog = json.loads(cache_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            logger.die(
                f"Could not parse Codex model cache {cache_path}: {exc}. "
                "Pass --model or run Codex to refresh its model catalog."
            )
        
        models = catalog.get("models") if isinstance(catalog, dict) else None
        candidates: list[tuple[int, int, str]] = []
        if isinstance(models, list):
            for index, entry in enumerate(models):
                if not isinstance(entry, dict):
                    continue
                slug = entry.get("slug")
                visibility = entry.get("visibility")
                if not isinstance(slug, str) or not slug.strip():
                    continue
                if visibility not in (None, "list"):
                    continue
                priority, fallback_order = cls.priority(entry, index)
                candidates.append((priority, fallback_order, slug.strip()))
        if not candidates:
            logger.die(
                f"Codex model cache does not contain an available model: {cache_path}. "
                "Pass --model or run Codex to refresh its model catalog."
            )
        return min(candidates)[2]


class Validation:
    @staticmethod
    def parse_size(size: str) -> tuple[int, int] | None:
        match = re.fullmatch(r"([1-9][0-9]*)x([1-9][0-9]*)", size)
        if not match:
            return None
        return int(match.group(1)), int(match.group(2))

    @staticmethod
    def is_gpt_image_2_model(model: str | None) -> bool:
        return bool(model and model.startswith(GPT_IMAGE_2_PREFIX))

    @staticmethod
    def validate_choice(value: str | None, allowed: set[str], option: str, logger: Logging) -> None:
        if value is not None and value not in allowed:
            values = ", ".join(sorted(allowed))
            logger.die(f"{option} must be one of {values}.")

    @staticmethod
    def validate_gpt_image_2_size(size: str, logger: Logging) -> None:
        parsed = Validation.parse_size(size)
        if parsed is None:
            logger.die("--size must be auto or WIDTHxHEIGHT, for example 1024x1024.")

        width, height = parsed
        max_edge = max(width, height)
        min_edge = min(width, height)
        total_pixels = width * height

        if max_edge > GPT_IMAGE_2_MAX_EDGE:
            logger.die("gpt-image-2 size maximum edge length must be less than or equal to 3840px.")
        if width % 16 != 0 or height % 16 != 0:
            logger.die("gpt-image-2 size width and height must be multiples of 16px.")
        if max_edge / min_edge > GPT_IMAGE_2_MAX_RATIO:
            logger.die("gpt-image-2 size long edge to short edge ratio must not exceed 3:1.")
        if total_pixels < GPT_IMAGE_2_MIN_PIXELS or total_pixels > GPT_IMAGE_2_MAX_PIXELS:
            logger.die(
                "gpt-image-2 size total pixels must be at least 655,360 and no more than 8,294,400."
            )

    @staticmethod
    def validate_size(size: str | None, image_model: str | None, logger: Logging) -> None:
        if size is None:
            return
        if size == "auto":
            return
        if Validation.is_gpt_image_2_model(image_model):
            Validation.validate_gpt_image_2_size(size, logger)
            return
        if Validation.parse_size(size) is None:
            logger.die("--size must be auto or WIDTHxHEIGHT, for example 1024x1024.")

    @staticmethod
    def validate_timezone(timezone_offset: str | None, logger: Logging) -> None:
        if timezone_offset is None:
            return
        try:
            Paths.parse_timezone_offset(timezone_offset)
        except ValueError:
            logger.die(
                "--timezone must be a UTC offset from -12:00 through +14:00 in H or H:MM format; "
                "examples: 1:30, 01:00, 1, +01:00, -01:00."
            )

    @staticmethod
    def validate(config: RequestConfig, logger: Logging) -> None:
        Validation.validate_choice(config.action, ALLOWED_ACTIONS, "--action", logger)
        Validation.validate_choice(config.background, ALLOWED_BACKGROUNDS, "--background", logger)
        Validation.validate_choice(config.input_fidelity, ALLOWED_INPUT_FIDELITIES, "--input-fidelity", logger)
        Validation.validate_choice(config.moderation, ALLOWED_MODERATIONS, "--moderation", logger)
        Validation.validate_choice(config.output_format, ALLOWED_OUTPUT_FORMATS, "--output-format", logger)
        Validation.validate_choice(config.quality, ALLOWED_QUALITIES, "--quality", logger)
        Validation.validate_choice(config.transport, ALLOWED_TRANSPORTS, "--transport", logger)
        Validation.validate_timezone(config.timezone, logger)
        image_model = config.effective_image_model if config.transport == "image-api" else config.image_model
        Validation.validate_size(config.size, image_model, logger)

        if config.timeout <= 0:
            logger.die("--timeout must be greater than 0 seconds.")

        if config.output_compression is not None:
            if config.output_compression < 0 or config.output_compression > 100:
                logger.die("--request-output-compression must be between 0 and 100.")
            if config.output_format not in {"jpeg", "webp"}:
                logger.die("--request-output-compression requires --output-format jpeg or --output-format webp.")
        if config.local_output_compression is not None:
            if config.output_compression is not None:
                logger.die("--local-output-compression and --request-output-compression are mutually exclusive.")
            if not 0 <= config.local_output_compression <= 100:
                logger.die("--local-output-compression must be between 0 and 100.")
            if config.output_format not in {"jpeg", "webp"}:
                logger.die("--local-output-compression requires --output-format jpeg or --output-format webp.")
            try:
                from PIL import Image
            except ImportError:
                logger.die("Local output compression requires Pillow. Install it with: python -m pip install Pillow")

        if config.partial_images is not None and (config.partial_images < 0 or config.partial_images > 3):
            logger.die("--partial-images must be between 0 and 3.")
        PartialJpeg.validate(config, logger)

        if config.background == "transparent":
            if config.output_format not in {"png", "webp"}:
                logger.die("--background transparent requires --output-format png or --output-format webp.")
            if config.uses_responses_transport and not config.image_model:
                logger.die("--background transparent requires an explicit --image-model with a Responses transport.")
            if Validation.is_gpt_image_2_model(image_model):
                logger.die("transparent backgrounds are not supported by gpt-image-2 image models.")

        if config.mask and not config.reference:
            logger.die("--mask requires at least one --reference image; the first reference is the edit target.")

        if config.input_fidelity:
            if config.uses_responses_transport and not config.image_model:
                logger.die("--input-fidelity requires an explicit --image-model with a Responses transport.")
            if Validation.is_gpt_image_2_model(image_model):
                logger.die("gpt-image-2 always uses high-fidelity image inputs; omit --input-fidelity.")
            if image_model in UNSUPPORTED_INPUT_FIDELITY_IMAGE_MODELS:
                logger.die(f"--input-fidelity is not supported by {image_model}.")

        if config.transport == "image-api":
            if config.instructions:
                logger.die("--instructions is only supported with --transport responses.")
            if config.action == "edit" and not config.reference:
                logger.die("--action edit requires at least one --reference image with --transport image-api.")


class Payloads:
    @staticmethod
    def build_image_tool(config: RequestConfig, logger: Logging) -> dict[str, Any]:
        tool: dict[str, Any] = {"type": "image_generation", "output_format": "png" if config.local_output_compression is not None else config.output_format}
        optional_fields = {
            "action": config.action,
            "background": config.background,
            "input_fidelity": config.input_fidelity,
            "model": config.image_model,
            "moderation": config.moderation,
            "output_compression": config.output_compression,
            "partial_images": config.partial_images,
            "quality": config.quality,
            "size": config.size,
        }
        for key, value in optional_fields.items():
            if value is not None:
                tool[key] = value
        if config.mask:
            tool["input_image_mask"] = {"image_url": Paths.data_url(Path(config.mask), logger)}
        return tool

    @staticmethod
    def build_responses_payload(config: RequestConfig, prompt: str, logger: Logging) -> dict[str, Any]:
        content: list[dict[str, str]] = []
        for reference in config.reference:
            content.append({"type": "input_image", "image_url": Paths.data_url(Path(reference), logger)})
        content.append({"type": "input_text", "text": prompt})

        payload: dict[str, Any] = {
            "model": CodexModels.resolve(config.model, config.auth_json, logger),
            "instructions": config.instructions or "",
            "input": [{"role": "user", "content": content}],
            "tools": [Payloads.build_image_tool(config, logger)],
            "tool_choice": "auto",
            "parallel_tool_calls": False,
            "stream": True,
            "store": False,
            "include": [],
        }
        if config.reasoning_effort is not None:
            payload["reasoning"] = {"effort": config.reasoning_effort}
        return payload

    @staticmethod
    def build_image_api_options(config: RequestConfig, prompt: str) -> dict[str, Any]:
        options: dict[str, Any] = {
            "prompt": prompt,
            "output_format": "png" if config.local_output_compression is not None else config.output_format,
            "response_format": "b64_json",
        }
        optional_fields = {
            "model": config.effective_image_model,
            "background": config.background,
            "input_fidelity": config.input_fidelity if config.uses_image_edit_endpoint else None,
            "moderation": config.moderation,
            "output_compression": config.output_compression,
            "partial_images": config.partial_images,
            "quality": config.quality,
            "size": config.size,
        }
        for key, value in optional_fields.items():
            if value is not None:
                options[key] = value
        if config.partial_images is not None:
            options["stream"] = True
        return options

    @staticmethod
    def build_image_api_edit_payload(
        config: RequestConfig,
        prompt: str,
        logger: Logging,
    ) -> dict[str, Any]:
        payload = Payloads.build_image_api_options(config, prompt)
        payload["images"] = [{"image_url": Paths.data_url(Path(reference), logger)} for reference in config.reference]
        if config.mask:
            payload["mask"] = {"image_url": Paths.data_url(Path(config.mask), logger)}
        return payload


class PartialJpeg:
    @staticmethod
    def background_color(value: str) -> tuple[int, int, int] | None:
        from PIL import ImageColor
        
        if value.lower() == "checkerboard":
            return None
        rgba = ImageColor.getcolor(value, "RGBA")
        if rgba[3] != 255:
            raise ValueError("The JPEG background must be opaque.")
        return rgba[:3]
    
    @staticmethod
    def validate(config: RequestConfig, logger: Logging) -> None:
        Validation.validate_choice(config.partial_output_format, {"jpg", "jpeg"}, "--partial-output-format", logger)
        if config.partial_output_compression is not None:
            if not 0 <= config.partial_output_compression <= 100:
                logger.die("--partial-output-compression must be between 0 and 100.")
        if config.partial_output_compression is not None or config.partial_background is not None:
            if not config.partial_output_format:
                logger.die("--partial-output-compression and --partial-background require --partial-output-format jpg.")
        if not config.partial_output_format:
            return
        if not config.save_partials:
            logger.die("--partial-output-format requires --partial-images between 1 and 3.")
        try:
            from PIL import Image, ImageDraw
            
            PartialJpeg.background_color(config.partial_background or DEFAULT_PARTIAL_BACKGROUND)
        except ImportError:
            logger.die("Partial JPEG output requires Pillow. Install it with: python -m pip install Pillow")
        except ValueError:
            logger.die("--partial-background must be an opaque color name, HEX color, or checkerboard.")
    
    @staticmethod
    def write(source: Any, path: Path, config: RequestConfig) -> None:
        from PIL import Image, ImageDraw
        
        color = PartialJpeg.background_color(config.partial_background or DEFAULT_PARTIAL_BACKGROUND)
        quality = config.partial_output_compression
        if quality is None:
            quality = DEFAULT_PARTIAL_JPEG_QUALITY
        with Image.open(source) as image, image.convert("RGBA") as rgba:
            with Image.new("RGB", rgba.size, color if color is not None else "white") as canvas:
                if color is None:
                    draw = ImageDraw.Draw(canvas)
                    cell = 16
                    for y in range(0, canvas.height, cell):
                        for x in range((1 - (y // cell) % 2) * cell, canvas.width, cell * 2):
                            draw.rectangle((x, y, x + cell - 1, y + cell - 1), fill="#cccccc")
                with rgba.getchannel("A") as alpha:
                    canvas.paste(rgba, (0, 0), alpha)
                temporary = tempfile.NamedTemporaryFile(
                    mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
                )
                temporary_path = Path(temporary.name)
                try:
                    with temporary as handle:
                        canvas.save(handle, format="JPEG", quality=quality)
                    temporary_path.replace(path)
                finally:
                    temporary_path.unlink(missing_ok=True)


class Output:
    @staticmethod
    def partial_output_path(final_path: Path, index: int | str, output_format: str | None = None) -> Path:
        suffix = ".jpg" if output_format in {"jpg", "jpeg"} else final_path.suffix
        return final_path.with_name(f"{final_path.stem}-partial-{index}{suffix}")

    @staticmethod
    def copy_result(source: Path, destination: str, *, force: bool, logger: Logging) -> Path:
        target = Path(destination)
        if target.exists() and target.is_dir():
            target = target / source.name
        if target.exists() and not force:
            logger.die(f"Copy target already exists: {target} (use --force to overwrite)")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        return target

    @staticmethod
    def partial_index(item: dict[str, Any], fallback: int) -> int | str:
        value = item.get("partial_image_index")
        if isinstance(value, int) and 0 <= value <= 3:
            return value
        return fallback

    @staticmethod
    def write_partial_image(
        item: dict[str, Any],
        final_path: Path,
        fallback_index: int,
        *,
        logger: Logging,
        verbose: bool,
        config: RequestConfig,
    ) -> tuple[Path, bytes] | None:
        """Save a preview; return comparison data only for unconverted image bytes."""
        image_b64 = item.get("partial_image_b64")
        if not Redaction.looks_like_image_base64(image_b64):
            return None
        image_bytes = base64.b64decode(image_b64)
        partial_path = Output.partial_output_path(
            final_path, Output.partial_index(item, fallback_index), config.partial_output_format,
        )
        if config.local_output_compression is not None and not config.partial_output_format:
            partial_path = partial_path.with_suffix(".png")
        comparable_partial = None
        if config.partial_output_format:
            with BytesIO(image_bytes) as source:
                PartialJpeg.write(source, partial_path, config)
        else:
            partial_path.write_bytes(image_bytes)
            comparable_partial = partial_path, image_bytes
        logger.info(f"Wrote partial {partial_path}")
        return comparable_partial

    @staticmethod
    def final_image_bytes(
        image_b64: str,
        last_partial: tuple[Path, bytes] | None,
        final_path: Path,
        *,
        logger: Logging,
        verbose: bool,
    ) -> tuple[bytes, bool]:
        image_bytes = base64.b64decode(image_b64)
        if last_partial:
            partial_path, partial_bytes = last_partial
            if partial_bytes == image_bytes:
                partial_path.replace(final_path)
                logger.debug(
                    f"Renamed final partial {partial_path} to {final_path}",
                    verbose=verbose,
                )
                return image_bytes, True
        return image_bytes, False

    @staticmethod
    def image_response_bytes(
        response: Any,
        *,
        logger: Logging,
        log_path: Path | None = None,
        show_response_details: bool = True,
    ) -> bytes:
        data = getattr(response, "data", None)
        if not data and isinstance(response, dict):
            data = response.get("data")
        if not data:
            logger.die(
                Redaction.format_stream_failure(
                    "No image data was returned by the Codex Image API.",
                    log_path=log_path,
                    last_item=response,
                    show_response_details=show_response_details,
                )
            )

        first = data[0]
        if isinstance(first, dict):
            image_b64 = first.get("b64_json")
        else:
            image_b64 = getattr(first, "b64_json", None)
        if not Redaction.looks_like_image_base64(image_b64):
            logger.die(
                Redaction.format_stream_failure(
                    "Codex Image API response did not include b64_json image data.",
                    log_path=log_path,
                    last_item=first,
                    show_response_details=show_response_details,
                )
            )
        return base64.b64decode(image_b64)


class LowMemoryOutput:
    @staticmethod
    def image_chunks(image_b64: str) -> Iterator[bytes]:
        # Base64 groups contain four characters; keep each decode aligned.
        for offset in range(0, len(image_b64), IMAGE_DECODE_CHUNK_SIZE):
            yield base64.b64decode(image_b64[offset:offset + IMAGE_DECODE_CHUNK_SIZE])
    
    @staticmethod
    def write_image(image_b64: str, path: Path) -> None:
        temporary = tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
        )
        temporary_path = Path(temporary.name)
        try:
            with temporary as handle:
                for chunk in LowMemoryOutput.image_chunks(image_b64):
                    handle.write(chunk)
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)
    
    @staticmethod
    def write_partial_image(
        item: dict[str, Any],
        final_path: Path,
        fallback_index: int,
        *,
        logger: Logging,
        verbose: bool,
        config: RequestConfig,
    ) -> Path | None:
        """Save a preview; return a comparison path only for unconverted image bytes."""
        image_b64 = item.get("partial_image_b64")
        if not Redaction.looks_like_image_base64(image_b64):
            return None
        partial_path = Output.partial_output_path(
            final_path, Output.partial_index(item, fallback_index), config.partial_output_format,
        )
        if config.local_output_compression is not None and not config.partial_output_format:
            partial_path = partial_path.with_suffix(".png")
        comparable_partial = None
        if config.partial_output_format:
            with tempfile.TemporaryFile(mode="w+b", dir=partial_path.parent) as source:
                for chunk in LowMemoryOutput.image_chunks(image_b64):
                    source.write(chunk)
                source.seek(0)
                PartialJpeg.write(source, partial_path, config)
        else:
            LowMemoryOutput.write_image(image_b64, partial_path)
            comparable_partial = partial_path
        logger.info(f"Wrote partial {partial_path}")
        return comparable_partial
    
    @staticmethod
    def write_final_image(
        image_b64: str,
        last_partial: Path | None,
        final_path: Path,
        *,
        logger: Logging,
        verbose: bool,
    ) -> None:
        if last_partial:
            with last_partial.open("rb") as handle:
                matches = all(handle.read(len(chunk)) == chunk for chunk in LowMemoryOutput.image_chunks(image_b64))
                matches = matches and not handle.read(1)
            if matches:
                last_partial.replace(final_path)
                logger.debug(
                    f"Renamed final partial {last_partial} to {final_path}",
                    verbose=verbose,
                )
                return
        LowMemoryOutput.write_image(image_b64, final_path)


class CodexClient:
    @staticmethod
    def create_openai(token: str, account_id: str | None, timeout_seconds: float, logger: Logging) -> Any:
        try:
            from openai import OpenAI
        except ImportError:
            logger.die("The openai package is not installed in the skill virtual environment.")

        headers = {}
        if account_id:
            headers["ChatGPT-Account-ID"] = account_id
        return OpenAI(
            api_key=token,
            base_url=CODEX_IMAGE_API_BASE_URL,
            default_headers=headers,
            timeout=timeout_seconds,
        )


class ResponsesTransport:
    def __init__(self, logger: Logging) -> None:
        self.logger = logger

    def stream_raw(
        self,
        payload: dict[str, Any],
        run: RunContext,
        config: RequestConfig,
    ) -> tuple[bytes, bool]:
        if run.log_path:
            run.log_path.parent.mkdir(parents=True, exist_ok=True)
            with run.log_path.open("a", encoding="utf-8") as log_handle:
                self.logger.write_responses_log_event(
                    log_handle,
                    "codex_image_gen.start",
                    self.logger.start_info(
                        endpoint=CODEX_RESPONSES_URL,
                        transport="responses-raw",
                        final_path=run.output_path,
                        invocation=run.invocation,
                        inputs=run.inputs,
                        request_payload=payload,
                        timeout_seconds=run.timeout_seconds,
                    ),
                )
        self.logger.info("--transport responses-raw is deprecated; use --transport responses.")

        headers = {
            "Authorization": "Bearer " + run.token,
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "OpenAI-Beta": DEFAULT_BETA_HEADER,
        }
        if run.account_id:
            headers["ChatGPT-Account-ID"] = run.account_id

        req = request.Request(
            CODEX_RESPONSES_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            response = request.urlopen(req, timeout=run.timeout_seconds)
        except error.HTTPError as exc:
            body = exc.read().decode("utf-8", "ignore")
            details = {"status": exc.code, "body": body[:2000], "endpoint": CODEX_RESPONSES_URL}
            self.logger.write_responses_failure_log(run.log_path, "response.request_failed", details)
            self.logger.die(
                Redaction.format_stream_failure(
                    (f"Codex Responses request failed with HTTP {exc.code}: {body[:2000]}" if config.show_response_details else "Codex Responses request failed."),
                    log_path=run.log_path,
                    last_item=details,
                    show_response_details=config.show_response_details,
                )
            )
        except error.URLError as exc:
            details = {"error": str(exc), "endpoint": CODEX_RESPONSES_URL}
            self.logger.write_responses_failure_log(run.log_path, "response.request_failed", details)
            self.logger.die(
                Redaction.format_stream_failure(
                    (f"Codex Responses request failed: {exc}" if config.show_response_details else "Codex Responses request failed."),
                    log_path=run.log_path,
                    last_item=details,
                    show_response_details=config.show_response_details,
                )
            )

        log_handle = None
        partial_count = 0
        last_partial: tuple[Path, bytes] | None = None
        last_item: Any = None
        last_output_item_done: Any = None
        try:
            if run.log_path:
                run.log_path.parent.mkdir(parents=True, exist_ok=True)
                log_handle = run.log_path.open("a", encoding="utf-8")
                self.logger.set_active_handle(log_handle)
            for raw in response:
                line = raw.decode("utf-8", "ignore").rstrip("\n")
                if not line.startswith("data:"):
                    if log_handle and line:
                        self.logger.write_responses_log_event(
                            log_handle,
                            "response.raw_line",
                            {"line": line},
                        )
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    item = json.loads(data)
                except json.JSONDecodeError:
                    if log_handle:
                        self.logger.write_responses_log_event(
                            log_handle,
                            "response.raw_data",
                            {"data": data},
                        )
                    continue
                last_item = item
                if log_handle:
                    self.logger.write_responses_log_event(log_handle, self.logger.responses_event_type(item), item)
                if isinstance(item, dict) and item.get("type") == "response.output_item.done":
                    last_output_item_done = item
                if (
                    config.save_partials
                    and isinstance(item, dict)
                    and item.get("type") == "response.image_generation_call.partial_image"
                ):
                    partial_count += 1
                    comparable_partial = Output.write_partial_image(
                        item,
                        run.output_path,
                        partial_count,
                        logger=self.logger,
                        verbose=config.verbose,
                        config=config,
                    )
                    if comparable_partial:
                        last_partial = comparable_partial
                    continue
                image_b64 = Redaction.scan_final_image_base64(item)
                if image_b64:
                    return Output.final_image_bytes(
                        image_b64,
                        last_partial,
                        run.output_path,
                        logger=self.logger,
                        verbose=config.verbose,
                    )
        finally:
            self.logger.set_active_handle(None)
            if log_handle:
                log_handle.close()
            response.close()
        self.logger.die(
            Redaction.format_stream_failure(
                "No generated image was found in the streamed response.",
                log_path=run.log_path,
                last_item=last_item,
                output_item_done=last_output_item_done,
                show_response_details=config.show_response_details,
            )
        )

    def stream_sdk(
        self,
        payload: dict[str, Any],
        run: RunContext,
        config: RequestConfig,
    ) -> tuple[bytes, bool]:
        client = CodexClient.create_openai(run.token, run.account_id, run.timeout_seconds, self.logger)
        log_handle = None
        stream = None
        if run.log_path:
            run.log_path.parent.mkdir(parents=True, exist_ok=True)
            log_handle = run.log_path.open("a", encoding="utf-8")
            self.logger.set_active_handle(log_handle)
            self.logger.write_responses_log_event(
                log_handle,
                "codex_image_gen.start",
                self.logger.start_info(
                    endpoint=CODEX_RESPONSES_URL,
                    transport="responses",
                    final_path=run.output_path,
                    invocation=run.invocation,
                    inputs=run.inputs,
                    request_payload=payload,
                    timeout_seconds=run.timeout_seconds,
                    client="openai-sdk",
                ),
            )
            log_handle.flush()
        try:
            stream = client.responses.create(
                **payload,
                extra_headers={"OpenAI-Beta": DEFAULT_BETA_HEADER},
                timeout=run.timeout_seconds,
            )
        except Exception as exc:
            details = {
                **Redaction.sdk_exception_details(exc),
                "endpoint": CODEX_RESPONSES_URL,
                "request": payload,
                "transport": "responses-sdk",
            }
            if log_handle:
                self.logger.write_responses_log_event(log_handle, "response.request_failed", details)
                log_handle.close()
                self.logger.set_active_handle(None)
                log_handle = None
            else:
                self.logger.write_responses_failure_log(run.log_path, "response.request_failed", details)
            self.logger.die(
                Redaction.format_stream_failure(
                    (f"Codex Responses SDK request failed: {exc}" if config.show_response_details else "Codex Responses SDK request failed."),
                    log_path=run.log_path,
                    last_item=details,
                    show_response_details=config.show_response_details,
                )
            )

        partial_count = 0
        last_partial: tuple[Path, bytes] | None = None
        last_item: Any = None
        last_output_item_done: Any = None
        try:
            for event in stream:
                item = Redaction.to_plain_data(event)
                last_item = item
                if log_handle:
                    self.logger.write_responses_sdk_log_item(log_handle, item)
                if isinstance(item, dict) and item.get("type") == "response.output_item.done":
                    last_output_item_done = item
                if (
                    config.save_partials
                    and isinstance(item, dict)
                    and item.get("type") == "response.image_generation_call.partial_image"
                ):
                    partial_count += 1
                    comparable_partial = Output.write_partial_image(
                        item,
                        run.output_path,
                        partial_count,
                        logger=self.logger,
                        verbose=config.verbose,
                        config=config,
                    )
                    if comparable_partial:
                        last_partial = comparable_partial
                    continue
                image_b64 = Redaction.scan_final_image_base64(item)
                if image_b64:
                    return Output.final_image_bytes(
                        image_b64,
                        last_partial,
                        run.output_path,
                        logger=self.logger,
                        verbose=config.verbose,
                    )
        except Exception as exc:
            details = {
                **Redaction.sdk_exception_details(exc),
                "endpoint": CODEX_RESPONSES_URL,
                "transport": "responses-sdk",
            }
            if log_handle:
                self.logger.write_responses_sdk_log_item(log_handle, {"type": "response.stream_error", **details})
                log_handle.close()
                self.logger.set_active_handle(None)
                log_handle = None
            self.logger.die(
                Redaction.format_stream_failure(
                    (f"Codex Responses SDK stream failed: {exc}" if config.show_response_details else "Codex Responses SDK stream failed."),
                    log_path=run.log_path,
                    last_item=last_item or details,
                    output_item_done=last_output_item_done,
                    show_response_details=config.show_response_details,
                )
            )
        finally:
            self.logger.set_active_handle(None)
            if log_handle:
                log_handle.close()
            close = getattr(stream, "close", None) if stream is not None else None
            if close:
                close()
        self.logger.die(
            Redaction.format_stream_failure(
                "No generated image was found in the streamed response.",
                log_path=run.log_path,
                last_item=last_item,
                output_item_done=last_output_item_done,
                show_response_details=config.show_response_details,
            )
        )


class LowMemoryResponsesTransport:
    def __init__(self, logger: Logging) -> None:
        self.logger = logger
    
    @staticmethod
    def decode_event(lines: list[bytes], event_type: str) -> dict[str, Any] | None:
        data = b"\n".join(lines)
        lines.clear()
        if data.strip() == b"[DONE]":
            return None
        item = json.loads(data)
        if not isinstance(item, dict):
            raise ValueError("Expected a JSON object in the Responses event stream.")
        if event_type:
            item.setdefault("type", event_type)
        return item
    
    @staticmethod
    def events(response: Any) -> Iterator[dict[str, Any]]:
        lines: list[bytes] = []
        event_type = ""
        for raw in response:
            if raw in (b"\n", b"\r\n", b"\r"):
                if lines:
                    item = LowMemoryResponsesTransport.decode_event(lines, event_type)
                    if item is None:
                        return
                    yield item
                    del item
                event_type = ""
            elif raw.startswith(b"data:"):
                start = 6 if raw[5:6] == b" " else 5
                end = len(raw)
                while end > start and raw[end - 1] in (10, 13):
                    end -= 1
                lines.append(raw[start:end])
            elif raw.startswith(b"event:"):
                event_type = raw[6:].strip().decode("utf-8")
            # Do not retain the wire representation while decoding the event.
            del raw
        if lines:
            item = LowMemoryResponsesTransport.decode_event(lines, event_type)
            if item is not None:
                yield item
    
    @staticmethod
    def open_request(req: request.Request, timeout_seconds: float) -> Any:
        # Retry transient failures up to twice before streaming begins.
        for attempt in range(3):
            delay = 0.5 * (2 ** attempt)
            try:
                return request.urlopen(req, timeout=timeout_seconds)
            except error.HTTPError as exc:
                retry_header = exc.headers.get("x-should-retry")
                retry = retry_header == "true" or (
                    retry_header != "false" and (exc.code in {408, 409, 429} or exc.code >= 500)
                )
                if not retry or attempt == 2:
                    raise
                try:
                    retry_ms = exc.headers.get("retry-after-ms")
                    retry_after = float(retry_ms) / 1000 if retry_ms else float(exc.headers.get("Retry-After", "0"))
                    if 0 < retry_after <= 60:
                        delay = retry_after
                except ValueError:
                    pass
                exc.close()
            except (error.URLError, TimeoutError, ConnectionError):
                if attempt == 2:
                    raise
            time.sleep(delay)
    
    def run(self, config: RequestConfig, prompt: str, run: RunContext) -> None:
        last_partial: Path | None = None
        last_item: Any = None
        last_output_item_done: Any = None
        stage = "request"
        run.log_path.parent.mkdir(parents=True, exist_ok=True)
        with run.log_path.open("a", encoding="utf-8") as log_handle:
            self.logger.set_active_handle(log_handle)
            try:
                payload = Payloads.build_responses_payload(config, prompt, self.logger)
                self.logger.write_responses_log_event(
                    log_handle,
                    "codex_image_gen.start",
                    self.logger.start_info(
                        endpoint=CODEX_RESPONSES_URL,
                        transport=config.transport,
                        final_path=run.output_path,
                        invocation=run.invocation,
                        inputs=run.inputs,
                        request_payload=payload,
                        timeout_seconds=run.timeout_seconds,
                        client="urllib",
                    ),
                )
                log_handle.flush()
                if config.transport in DEPRECATED_TRANSPORTS:
                    self.logger.info("--transport responses-raw is deprecated; use --transport responses.")
                headers = {
                    "Authorization": "Bearer " + run.token,
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                    "OpenAI-Beta": DEFAULT_BETA_HEADER,
                    "User-Agent": "codex-imagegen-free-reference",
                }
                if run.account_id:
                    headers["ChatGPT-Account-ID"] = run.account_id
                req = request.Request(
                    CODEX_RESPONSES_URL,
                    data=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                del payload
                response = self.open_request(req, run.timeout_seconds)
                # Reference images and the serialized upload are no longer needed.
                req.data = None
                del req
                stage = "stream"
                partial_count = 0
                with response:
                    for item in self.events(response):
                        try:
                            last_item = Redaction.responses_stream_item(item)
                            self.logger.write_responses_log_event(
                                log_handle, self.logger.responses_event_type(item), item,
                            )
                            event_type = item.get("type")
                            if event_type == "response.output_item.done":
                                last_output_item_done = last_item
                            if item.get("error") or event_type in {"error", "response.failed", "response.incomplete"}:
                                raise ValueError("The server returned a failed or incomplete response.")
                            if event_type == "response.image_generation_call.partial_image":
                                if config.save_partials:
                                    partial_count += 1
                                    comparable_partial = LowMemoryOutput.write_partial_image(
                                        item,
                                        run.output_path,
                                        partial_count,
                                        logger=self.logger,
                                        verbose=config.verbose,
                                        config=config,
                                    )
                                    if comparable_partial:
                                        last_partial = comparable_partial
                                continue
                            image_b64 = Redaction.scan_final_image_base64(item)
                            if image_b64:
                                LowMemoryOutput.write_final_image(
                                    image_b64,
                                    last_partial,
                                    run.output_path,
                                    logger=self.logger,
                                    verbose=config.verbose,
                                )
                                return
                        finally:
                            del item
            except Exception as exc:
                details: dict[str, Any] = {"error": str(exc), "endpoint": CODEX_RESPONSES_URL}
                if isinstance(exc, error.HTTPError):
                    try:
                        details["status"] = exc.code
                        details["body"] = exc.read(4000).decode("utf-8", "replace")
                    finally:
                        exc.close()
                self.logger.write_responses_log_event(log_handle, f"response.{stage}_failed", details)
                self.logger.die(
                    Redaction.format_stream_failure(
                        (f"Codex Responses {stage} failed: {exc}" if config.show_response_details else f"Codex Responses {stage} failed."),
                        log_path=run.log_path,
                        last_item=last_item or details,
                        output_item_done=last_output_item_done,
                        show_response_details=config.show_response_details,
                    )
                )
            finally:
                self.logger.set_active_handle(None)
        self.logger.die(
            Redaction.format_stream_failure(
                "No generated image was found in the streamed response.",
                log_path=run.log_path,
                last_item=last_item,
                output_item_done=last_output_item_done,
                show_response_details=config.show_response_details,
            )
        )


class ImageApiTransport:
    def __init__(self, logger: Logging) -> None:
        self.logger = logger

    def run_low_memory(self, config: RequestConfig, prompt: str, run: RunContext) -> None:
        edit = config.uses_image_edit_endpoint
        payload = (
            Payloads.build_image_api_edit_payload(config, prompt, self.logger)
            if edit else Payloads.build_image_api_options(config, prompt)
        )
        if edit and payload.get("stream"):
            self.logger.die("--partial-images with --transport image-api edit is not supported; use --transport responses.")
        endpoint = CODEX_IMAGE_EDITS_URL if edit else CODEX_IMAGE_GENERATIONS_URL
        self.logger.configure(run.log_path, "image-jsonl")
        self.logger.write_image_api_start_log(run.log_path, self.logger.start_info(
            endpoint=endpoint, transport="image-api", final_path=run.output_path,
            invocation=run.invocation, inputs=run.inputs, request_payload=payload,
            timeout_seconds=run.timeout_seconds, client="urllib",
        ))
        headers = {
            "Authorization": "Bearer " + run.token,
            "Content-Type": "application/json",
            "User-Agent": "codex-imagegen-free-reference",
        }
        if run.account_id:
            headers["ChatGPT-Account-ID"] = run.account_id
        req = request.Request(endpoint, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        streaming_requested = bool(payload.get("stream"))
        del payload
        try:
            response = LowMemoryResponsesTransport.open_request(req, run.timeout_seconds)
            req.data = None
            with response:
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if content_type == "text/event-stream":
                    last_item = None
                    count = 0
                    for item in self.json_stream_events(response):
                        last_item = item
                        with run.log_path.open("a", encoding="utf-8") as log_handle:
                            self.logger.write_image_api_log_event(log_handle, "image_api.response_event", item)
                        if isinstance(item, dict) and (
                            "partial_image_b64" in item or "partial" in str(item.get("type", ""))
                        ):
                            partial = item.get("partial_image_b64") or item.get("b64_json")
                            if config.save_partials and Redaction.looks_like_image_base64(partial):
                                count += 1
                                LowMemoryOutput.write_partial_image(
                                    {**item, "partial_image_b64": partial}, run.output_path, count,
                                    logger=self.logger, verbose=config.verbose, config=config,
                                )
                            continue
                        image_b64 = Redaction.scan_final_image_base64(item)
                        if image_b64:
                            LowMemoryOutput.write_image(image_b64, run.output_path)
                            return
                    self.logger.die(Redaction.format_stream_failure(
                        "No generated image was found in the streamed Codex Image API response.",
                        log_path=run.log_path, last_item=last_item, show_response_details=config.show_response_details,
                    ))
                data = json.load(response)
                self.logger.write_image_api_response_log(run.log_path, data, status="received")
                images = data.get("data") if isinstance(data, dict) else None
                image_b64 = images[0].get("b64_json") if images and isinstance(images[0], dict) else None
                if not Redaction.looks_like_image_base64(image_b64):
                    self.logger.die(Redaction.format_stream_failure(
                        "No image data was returned by the Codex Image API.", log_path=run.log_path,
                        last_item=data, show_response_details=config.show_response_details,
                    ))
                LowMemoryOutput.write_image(image_b64, run.output_path)
                if streaming_requested:
                    self.logger.info("The Image API returned a final JSON image instead of streamed partial previews.")
        except Exception as exc:
            details = {"error": str(exc)}
            if isinstance(exc, error.HTTPError):
                details["status"] = exc.code
                details["body"] = exc.read(4000).decode("utf-8", "replace")
                exc.close()
            self.logger.write_image_api_failure_log(
                run.log_path, status_code=details.get("status"),
                response_text=details.get("body"), error_message=str(exc),
            )
            self.logger.die(Redaction.format_stream_failure(
                f"Codex Image API request failed: {exc}" if config.show_response_details else "Codex Image API request failed.",
                log_path=run.log_path, last_item=details, show_response_details=config.show_response_details,
            ))

    def request_edit(
        self,
        payload: dict[str, Any],
        run: RunContext,
        config: RequestConfig,
    ) -> bytes:
        if payload.get("stream"):
            self.logger.die("--partial-images with --transport image-api edit is not supported; use --transport responses.")
        headers = {
            "Authorization": "Bearer " + run.token,
            "Content-Type": "application/json",
            "User-Agent": "codex-imagegen-free-reference",
        }
        if run.account_id:
            headers["ChatGPT-Account-ID"] = run.account_id
        try:
            import httpx

            response = httpx.post(
                CODEX_IMAGE_EDITS_URL,
                headers=headers,
                json=payload,
                timeout=run.timeout_seconds,
            )
            if response.status_code >= 400:
                failure = self.logger.write_image_api_failure_log(
                    run.log_path,
                    status_code=response.status_code,
                    response_text=response.text,
                )
                self.logger.die(
                    Redaction.format_stream_failure(
                        (f"Codex Image API edit request failed with HTTP {response.status_code}: "
                        f"{response.text[:2000]}" if config.show_response_details else "Codex Image API edit request failed."),
                        log_path=run.log_path,
                        last_item=failure,
                        show_response_details=config.show_response_details,
                    )
                )
            try:
                data = response.json()
            except Exception as exc:
                failure = self.logger.write_image_api_failure_log(
                    run.log_path,
                    status_code=response.status_code,
                    response_text=response.text,
                    error_message=f"Could not parse JSON response: {exc}",
                )
                self.logger.die(
                    Redaction.format_stream_failure(
                        (f"Codex Image API edit response was not valid JSON: {exc}" if config.show_response_details else "Codex Image API edit response was not valid JSON."),
                        log_path=run.log_path,
                        last_item=failure,
                        show_response_details=config.show_response_details,
                    )
                )
            self.logger.write_image_api_response_log(run.log_path, data, status="completed")
        except Exception as exc:
            failure = self.logger.write_image_api_failure_log(
                run.log_path,
                error_message=str(exc),
            )
            self.logger.die(
                Redaction.format_stream_failure(
                    (f"Codex Image API edit request failed: {exc}" if config.show_response_details else "Codex Image API edit request failed."),
                    log_path=run.log_path,
                    last_item=failure,
                    show_response_details=config.show_response_details,
                )
            )
        return Output.image_response_bytes(
            data,
            logger=self.logger,
            log_path=run.log_path,
            show_response_details=config.show_response_details,
        )

    def stream_response(
        self,
        stream: Any,
        run: RunContext,
        config: RequestConfig,
    ) -> bytes:
        partial_count = 0
        last_item: Any = None
        run.log_path.parent.mkdir(parents=True, exist_ok=True)
        with run.log_path.open("a", encoding="utf-8") as log_handle:
            self.logger.set_active_handle(log_handle)
            try:
                for event in stream:
                    item = Redaction.to_plain_data(event)
                    last_item = item
                    self.logger.write_image_api_log_event(log_handle, "image_api.response_event", item)
                    if isinstance(item, dict) and (
                        "partial_image_b64" in item or "partial" in str(item.get("type", ""))
                    ):
                        if config.save_partials:
                            partial_b64 = item.get("partial_image_b64") or item.get("b64_json")
                            if Redaction.looks_like_image_base64(partial_b64):
                                partial_count += 1
                                Output.write_partial_image(
                                    {**item, "partial_image_b64": partial_b64}, run.output_path, partial_count,
                                    logger=self.logger, verbose=config.verbose, config=config,
                                )
                        continue
                    image_b64 = Redaction.scan_final_image_base64(item)
                    if image_b64:
                        return base64.b64decode(image_b64)
            finally:
                self.logger.set_active_handle(None)
        self.logger.die(
            Redaction.format_stream_failure(
                "No generated image was found in the streamed Codex Image API response.",
                log_path=run.log_path,
                last_item=last_item,
                show_response_details=config.show_response_details,
            )
        )

    @staticmethod
    def json_stream_events(lines: Any) -> Any:
        for raw in lines:
            line = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else raw
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                yield json.loads(data)
            except json.JSONDecodeError:
                continue

    def stream_json_response(
        self,
        response: Any,
        run: RunContext,
        config: RequestConfig,
    ) -> bytes:
        try:
            return self.stream_response(self.json_stream_events(response), run, config)
        finally:
            response.close()

    def run(self, config: RequestConfig, prompt: str, run: RunContext) -> bytes:
        if config.uses_image_edit_endpoint:
            payload = Payloads.build_image_api_edit_payload(config, prompt, self.logger)
            start_info = self.logger.start_info(
                endpoint=CODEX_IMAGE_EDITS_URL,
                transport="image-api",
                final_path=run.output_path,
                invocation=run.invocation,
                inputs=run.inputs,
                request_payload=payload,
                timeout_seconds=run.timeout_seconds,
                client="httpx-json",
            )
            self.logger.write_image_api_start_log(run.log_path, start_info)
            return self.request_edit(payload, run, config)

        client = CodexClient.create_openai(run.token, run.account_id, run.timeout_seconds, self.logger)
        options = Payloads.build_image_api_options(config, prompt)
        start_info = self.logger.start_info(
            endpoint=CODEX_IMAGE_GENERATIONS_URL,
            transport="image-api",
            final_path=run.output_path,
            invocation=run.invocation,
            inputs=run.inputs,
            request_payload=options,
            timeout_seconds=run.timeout_seconds,
            client="openai-sdk",
        )
        self.logger.configure(run.log_path, "image-jsonl")
        self.logger.write_image_api_start_log(run.log_path, start_info)
        try:
            with client.images.with_streaming_response.generate(**options, timeout=run.timeout_seconds) as response:
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if content_type == "text/event-stream":
                    if not options.get("stream"):
                        return self.stream_response(self.json_stream_events(response.iter_lines()), run, config)
                    return self.stream_response(response.parse(), run, config)
                try:
                    data = response.json()
                except (ValueError, UnicodeError) as exc:
                    failure = self.logger.write_image_api_failure_log(
                        run.log_path,
                        status_code=response.status_code,
                        response_text=response.text(),
                        error_message=f"Could not parse image JSON response ({content_type or 'missing Content-Type'}): {exc}",
                    )
                    self.logger.die(
                        Redaction.format_stream_failure(
                            "Codex Image API response was not valid JSON.",
                            log_path=run.log_path,
                            last_item=failure,
                            show_response_details=config.show_response_details,
                        )
                    )
                self.logger.write_image_api_response_log(run.log_path, data, status="received")
                image = Output.image_response_bytes(
                    data,
                    logger=self.logger,
                    log_path=run.log_path,
                    show_response_details=config.show_response_details,
                )
                if options.get("stream"):
                    self.logger.info("The Image API returned a final JSON image instead of streamed partial previews.")
                return image
        except Exception as exc:
            failure = self.logger.write_image_api_failure_log(
                run.log_path,
                error_message=str(exc),
            )
            self.logger.die(
                Redaction.format_stream_failure(
                    (f"Codex Image API request failed: {exc}" if config.show_response_details else "Codex Image API request failed."),
                    log_path=run.log_path,
                    last_item=failure,
                    show_response_details=config.show_response_details,
                )
            )


class Cli:
    def __init__(self, logger: Logging | None = None) -> None:
        self.logger = logger or Logging()

    @staticmethod
    def build_parser() -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(
            description="Generate images through Codex auth with optional local reference images.",
            formatter_class=lambda prog: argparse.HelpFormatter(prog, width=HELP_FORMATTER_WIDTH),
        )
        parser.add_argument("--prompt")
        parser.add_argument("--prompt-file")
        parser.add_argument("--reference", action="append", default=[], help="Local reference image path; repeat to attach multiple images.")
        parser.add_argument(
            "--name",
            help="Human-readable filename suffix used after the UUID; overrides copy-target and prompt-derived names.",
        )
        parser.add_argument(
            "--copy-to",
            help="Optional project-local file or directory; a file target names the original when --name is omitted.",
        )
        parser.add_argument("--force", action="store_true", help="Allow overwriting the --copy-to target.")
        parser.add_argument(
            "--transport",
            choices=sorted(ALLOWED_TRANSPORTS),
            default=DEFAULT_TRANSPORT,
            help=(
                "Request path to use. responses (default) calls Codex /responses through "
                "the OpenAI SDK with the hosted image_generation tool; responses-raw is "
                "the deprecated raw SSE fallback; image-api calls Codex /images/generations "
                "or /images/edits."
            ),
        )
        parser.add_argument(
            "--low-memory",
            action="store_true",
            help=(
                "Use standard-library HTTP and chunked image saving for Responses and Image API transports. "
                "Opt-in; the default responses path uses the OpenAI SDK."
            ),
        )
        parser.add_argument(
            "--model",
            help=(
                "Model for the selected transport. Responses resolves the current Codex "
                "model cache when omitted; image-api omits the model to use the server default."
            ),
        )
        parser.add_argument(
            "--reasoning-effort",
            help=(
                "Optional Responses reasoning.effort value. Omit this option to use the "
                "resolved model/server default. Supported values depend on the model and "
                "additional values may become available. See "
                "https://developers.openai.com/api/docs/guides/reasoning."
            ),
        )
        parser.add_argument("--image-model", help="Optional GPT Image model; for image-api this overrides --model.")
        parser.add_argument("--output-format", default=DEFAULT_OUTPUT_FORMAT)
        parser.add_argument("--size", help="Optional image size, such as auto, 1024x1024, or 2048x1152.")
        parser.add_argument("--quality", help="Optional rendering quality: low, medium, high, or auto.")
        parser.add_argument("--background", help="Optional background behavior: transparent, opaque, or auto.")
        parser.add_argument("--request-output-compression", type=int, help="Request output compression level 0-100 for JPEG and WebP outputs; the API may not apply it.")
        parser.add_argument("--local-output-compression", type=int, help="Encode the PNG response locally as JPEG or WebP at quality 0-100; mutually exclusive with request compression.")
        parser.add_argument("--moderation", help="Optional image moderation level: auto or low.")
        parser.add_argument("--action", help="Optional image tool action: generate, edit, or auto.")
        parser.add_argument("--partial-images", type=int, help="Number of streamed partial images to request, 0-3.")
        parser.add_argument(
            "--partial-output-format", choices=("jpg", "jpeg"),
            help="Locally save partial previews as .jpg files; requires --partial-images 1-3 and Pillow.",
        )
        parser.add_argument(
            "--partial-output-compression", type=int,
            help="Partial JPEG quality 0-100 (higher means better quality/larger files; default: 90), independent of request output compression.",
        )
        parser.add_argument(
            "--partial-background",
            help="Partial JPEG transparency background: color name, HEX, or checkerboard (default: white).",
        )
        parser.add_argument(
            "--timeout",
            type=float,
            default=DEFAULT_REQUEST_TIMEOUT_SECONDS,
            help=f"Network request timeout in seconds. Defaults to {DEFAULT_REQUEST_TIMEOUT_SECONDS}.",
        )
        parser.add_argument(
            "--timezone",
            help=(
                "Fixed UTC offset used for the dated output directory. "
                "Accepted examples: 1:30, 01:00, 1, +01:00, -01:00. "
                "Defaults to the runtime's local time zone."
            ),
        )
        parser.add_argument("--input-fidelity", help="Optional input fidelity for models that allow explicit selection: high or low.")
        parser.add_argument("--mask", help="Optional local mask image for inpainting; requires at least one --reference.")
        parser.add_argument("--instructions")
        parser.add_argument("--auth-json", help="Path to Codex auth.json. When provided, this exact file overrides automatic discovery.")
        parser.add_argument(
            "--hide-response-details",
            action="store_true",
            help="Omit response and exception details from error messages; redacted logs are still written.",
        )
        parser.add_argument("--verbose", action="store_true", help="Print debug details.")
        parser.add_argument("--dry-run", action="store_true")
        return parser

    @staticmethod
    def normalize_timezone_argv(argv: list[str]) -> list[str]:
        normalized = []
        index = 0
        while index < len(argv):
            value = argv[index]
            if value == "--timezone" and index + 1 < len(argv):
                timezone_value = argv[index + 1]
                if timezone_value.startswith("-") and not timezone_value.startswith("--"):
                    normalized.append(f"--timezone={timezone_value}")
                    index += 2
                    continue
            normalized.append(value)
            index += 1
        return normalized

    def parse_config(self, argv: list[str] | None = None) -> RequestConfig:
        effective_argv = list(sys.argv[1:] if argv is None else argv)
        args = self.build_parser().parse_args(self.normalize_timezone_argv(effective_argv))
        return RequestConfig.from_namespace(args)

    def read_prompt(self, config: RequestConfig) -> str:
        if config.prompt and config.prompt_file:
            self.logger.die("Use --prompt or --prompt-file, not both.")
        if config.prompt_file:
            path = Path(config.prompt_file)
            if not path.exists():
                self.logger.die(f"Prompt file not found: {path}")
            text = path.read_text(encoding="utf-8").strip()
        elif config.prompt:
            text = config.prompt.strip()
        else:
            self.logger.die("Missing prompt. Use --prompt or --prompt-file.")
        if not text:
            self.logger.die("Prompt is empty.")
        return text

    def dry_run_preview(self, config: RequestConfig, prompt: str, out_path: Path) -> dict[str, Any]:
        local_output = {}
        if config.local_output_compression is not None:
            local_output["local_output"] = {"format": config.output_format, "compression": config.local_output_compression}
        if config.partial_output_format:
            local_output["partial_output"] = {
                "format": "jpg",
                "compression": config.partial_output_compression
                if config.partial_output_compression is not None else DEFAULT_PARTIAL_JPEG_QUALITY,
                "background": config.partial_background or DEFAULT_PARTIAL_BACKGROUND,
            }
        if config.uses_responses_transport:
            payload = Payloads.build_responses_payload(config, prompt, self.logger)
            return {
                "endpoint": CODEX_RESPONSES_URL,
                "output": str(out_path),
                "log": str(Paths.log_path(out_path)),
                "transport": config.transport,
                "low_memory": config.low_memory,
                "deprecated": config.transport in DEPRECATED_TRANSPORTS,
                "timeout_seconds": config.timeout_seconds,
                "timezone": config.timezone,
                **local_output,
                **Redaction.responses_preview(payload),
            }
        options = Payloads.build_image_api_options(config, prompt)
        return {
            "endpoint": CODEX_IMAGE_EDITS_URL
            if config.uses_image_edit_endpoint
            else CODEX_IMAGE_GENERATIONS_URL,
            "output": str(out_path),
            "log": str(Paths.log_path(out_path)),
            "timeout_seconds": config.timeout_seconds,
            "timezone": config.timezone,
            **local_output,
            **Redaction.image_api_preview(config, options),
        }

    def execute(self, config: RequestConfig, prompt: str, out_path: Path, argv: list[str]) -> int:
        log_path = Paths.log_path(out_path)
        if config.uses_responses_transport:
            self.logger.configure(log_path, "responses-event")
        else:
            self.logger.configure(log_path, "image-jsonl")
        invocation, inputs = ExecutionMetadata.build(argv, config)
        token, account_id = Paths.read_codex_auth(config.auth_json, self.logger)
        run = RunContext(
            output_path=out_path,
            log_path=log_path,
            token=token,
            account_id=account_id,
            timeout_seconds=config.timeout_seconds,
            started=time.time(),
            invocation=invocation,
            inputs=inputs,
        )

        final_written = False
        if config.low_memory and config.uses_responses_transport:
            LowMemoryResponsesTransport(self.logger).run(config, prompt, run)
            final_written = True
        elif config.low_memory:
            ImageApiTransport(self.logger).run_low_memory(config, prompt, run)
            final_written = True
        elif config.uses_responses_transport:
            payload = Payloads.build_responses_payload(config, prompt, self.logger)
            responses = ResponsesTransport(self.logger)
            if config.transport in DEPRECATED_TRANSPORTS:
                image_bytes, final_written = responses.stream_raw(payload, run, config)
            else:
                image_bytes, final_written = responses.stream_sdk(payload, run, config)
        else:
            image_bytes = ImageApiTransport(self.logger).run(config, prompt, run)
        
        if not final_written:
            out_path.write_bytes(image_bytes)
        if config.local_output_compression is not None:
            from PIL import Image

            with Image.open(out_path) as image:
                if image.format != "PNG":
                    self.logger.die("Local output compression requires a PNG response.")
                with tempfile.NamedTemporaryFile(mode="wb", dir=out_path.parent, prefix=f".{out_path.name}.", suffix=".tmp", delete=False) as handle:
                    temporary_path = Path(handle.name)
                    try:
                        if config.output_format == "jpeg" and image.mode not in {"RGB", "L"}:
                            with image.convert("RGBA") as rgba, Image.new("RGB", image.size, "white") as canvas:
                                with rgba.getchannel("A") as alpha:
                                    canvas.paste(rgba, (0, 0), alpha)
                                canvas.save(handle, format="JPEG", quality=config.local_output_compression)
                        else:
                            image.save(handle, format=config.output_format.upper(), quality=config.local_output_compression)
                    except BaseException:
                        temporary_path.unlink(missing_ok=True)
                        raise
            temporary_path.replace(out_path)
        self.logger.info(f"Wrote {out_path}")
        if config.copy_to:
            copied = Output.copy_result(out_path, config.copy_to, force=config.force, logger=self.logger)
            self.logger.info(f"Copied {copied}")
        self.logger.info(f"Completed in {time.time() - run.started:.1f}s")
        return 0

    def main(self, argv: list[str] | None = None) -> int:
        effective_argv = list(sys.argv[1:] if argv is None else argv)
        config = self.parse_config(effective_argv)
        Validation.validate(config, self.logger)
        prompt = self.read_prompt(config)
        out_path = Paths.output_path(
            Paths.resolve_output_name(config.name, config.copy_to, prompt),
            config.output_format,
            config.auth_json,
            config.timezone,
        )

        if config.dry_run:
            print(json.dumps(self.dry_run_preview(config, prompt, out_path), ensure_ascii=False, indent=2))
            return 0

        return self.execute(config, prompt, out_path, effective_argv)


def main() -> int:
    return Cli().main()


if __name__ == "__main__":
    raise SystemExit(main())
