"""One-shot isolated worker process for bounded Jinja2 prompt rendering.

Launched via ``subprocess.Popen([sys.executable, "-I", __file__], ...)`` so
Django and package ``__init__.py`` trees are never imported into the worker.
Applies RLIMIT_AS (above measured baseline VmSize) and RLIMIT_CPU after all
imports complete, renders one template, writes a JSON response, and exits.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import resource
import sys
from typing import Any


def _load_prompt_sandbox():
    sandbox_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "prompt_sandbox.py"
    )
    spec = importlib.util.spec_from_file_location(
        "_prompt_sandbox_isolated", sandbox_path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Unable to load prompt_sandbox module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _decode_value(value: Any, *, json_str_cls: type, markup_cls: type) -> Any:
    if isinstance(value, list):
        return [
            _decode_value(item, json_str_cls=json_str_cls, markup_cls=markup_cls)
            for item in value
        ]
    if isinstance(value, dict):
        if len(value) == 1:
            if "__t__" in value:
                return tuple(
                    _decode_value(
                        item, json_str_cls=json_str_cls, markup_cls=markup_cls
                    )
                    for item in value["__t__"]
                )
            if "__j__" in value:
                inner = value["__j__"]
                data = _decode_value(
                    inner["d"], json_str_cls=json_str_cls, markup_cls=markup_cls
                )
                return json_str_cls(data, inner["r"])
            if "__m__" in value:
                return markup_cls(value["__m__"])
            if "__b__" in value:
                return base64.b64decode(value["__b__"].encode("ascii"))
            if "__d__" in value:
                return {
                    k: _decode_value(
                        v, json_str_cls=json_str_cls, markup_cls=markup_cls
                    )
                    for k, v in value["__d__"].items()
                }
        return {
            k: _decode_value(v, json_str_cls=json_str_cls, markup_cls=markup_cls)
            for k, v in value.items()
        }
    return value


def _current_vmsize_bytes() -> int:
    try:
        with open("/proc/self/status", encoding="ascii") as status_file:
            for line in status_file:
                if line.startswith("VmSize:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
    except OSError:
        pass
    return 0


def _apply_limits(max_memory_bytes: int, max_cpu_seconds: int) -> None:
    if max_cpu_seconds > 0:
        try:
            soft, hard = resource.getrlimit(resource.RLIMIT_CPU)
            target = (
                max_cpu_seconds
                if hard == resource.RLIM_INFINITY
                else min(max_cpu_seconds, hard)
            )
            resource.setrlimit(resource.RLIMIT_CPU, (target, target))
        except (OSError, ValueError):
            pass

    if max_memory_bytes > 0 and hasattr(resource, "RLIMIT_AS"):
        try:
            baseline = _current_vmsize_bytes()
            desired = baseline + max_memory_bytes if baseline > 0 else max_memory_bytes
            soft, hard = resource.getrlimit(resource.RLIMIT_AS)
            if hard != resource.RLIM_INFINITY:
                desired = min(desired, hard)
            resource.setrlimit(resource.RLIMIT_AS, (desired, desired))
        except (OSError, ValueError):
            pass


def _write_response(payload: dict[str, Any]) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def main() -> int:
    sandbox = _load_prompt_sandbox()
    from jinja2 import TemplateError, TemplateSyntaxError
    from markupsafe import Markup

    raw = sys.stdin.buffer.read()
    if not raw:
        return 0
    req = json.loads(raw.decode("utf-8"))
    template_str: str = req["template"]
    variables: dict[str, Any] = _decode_value(
        req["variables"], json_str_cls=sandbox.JsonStr, markup_cls=Markup
    )
    max_render_chars: int = int(req["max_render_chars"])
    max_memory_bytes: int = int(req["max_memory_bytes"])
    max_cpu_seconds: int = int(req["max_cpu_seconds"])
    strict = req.get("strict") is True

    _apply_limits(max_memory_bytes, max_cpu_seconds)

    try:
        rendered = sandbox.render_in_sandbox(
            template_str,
            variables,
            max_render_chars=max_render_chars,
            strict=strict,
        )
    except sandbox.UnresolvedTemplateNamesError as error:
        # Only the missing names (template identifiers) cross the boundary.
        _write_response({"ok": False, "error": "unresolved", "names": error.names})
        return 0
    except (sandbox.PromptRenderLimitError, MemoryError, RecursionError):
        _write_response({"ok": False, "error": "limit"})
        return 0
    except sandbox.SecurityError:
        _write_response({"ok": False, "error": "security"})
        return 0
    except TemplateSyntaxError:
        _write_response({"ok": False, "error": "syntax"})
        return 0
    except TemplateError:
        _write_response({"ok": False, "error": "template"})
        return 0
    except Exception:  # noqa: BLE001 - never leak internal values across worker boundary
        _write_response({"ok": False, "error": "limit"})
        return 0

    _write_response({"ok": True, "rendered": rendered})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
