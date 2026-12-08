from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

try:
    import groq as groq_sdk
    from groq import Groq
except ImportError:  # pragma: no cover - exercised on machines without the SDK
    groq_sdk = None
    Groq = None

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - environment variables can still be supplied directly
    load_dotenv = None


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODEL = "llama-3.3-70b-versatile"
REQUEST_TIMEOUT_SECONDS = 15.0
QUESTION = "Jelaskan secara singkat fungsi sistem SCADA distribusi listrik."


def _key_is_available(api_key: str) -> bool:
    return bool(api_key and "tempel_api_key" not in api_key.lower())


def _error_code(error: Exception) -> str:
    if groq_sdk is not None:
        if isinstance(error, groq_sdk.AuthenticationError):
            return "AUTHENTICATION_ERROR"
        if isinstance(error, groq_sdk.PermissionDeniedError):
            return "PERMISSION_ERROR"
        if isinstance(error, groq_sdk.NotFoundError):
            return "MODEL_NOT_FOUND"
        if isinstance(error, groq_sdk.RateLimitError):
            return "RATE_LIMIT"
        if isinstance(error, groq_sdk.APITimeoutError):
            return "TIMEOUT"
        if isinstance(error, groq_sdk.APIConnectionError):
            return "NETWORK_ERROR"
        if isinstance(error, groq_sdk.InternalServerError):
            return "SERVER_ERROR"

    status_code = _http_status(error)
    if status_code in (401,):
        return "AUTHENTICATION_ERROR"
    if status_code == 403:
        return "PERMISSION_ERROR"
    if status_code == 404:
        return "MODEL_NOT_FOUND"
    if status_code == 400:
        return "MODEL_ERROR"
    if status_code == 429:
        return "RATE_LIMIT"
    if status_code in (408, 504):
        return "TIMEOUT"
    if status_code is not None and status_code >= 500:
        return "SERVER_ERROR"
    if groq_sdk is not None and isinstance(error, groq_sdk.APIConnectionError):
        return "NETWORK_ERROR"
    return "GROQ_API_ERROR"


def _http_status(value: Any) -> int | None:
    status = getattr(value, "status_code", None)
    if status is not None:
        return status
    response = getattr(value, "response", None)
    return getattr(response, "status_code", None)


def _request_id(value: Any, secret: str = "") -> str | None:
    request_id = getattr(value, "_request_id", None) or getattr(value, "request_id", None)
    if request_id:
        request_id = str(request_id)
        return None if secret and secret in request_id else request_id

    response = getattr(value, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None:
        request_id = headers.get("x-request-id") or headers.get("request-id")
        if request_id:
            request_id = str(request_id)
            return None if secret and secret in request_id else request_id
    return None


def _test_result(
    success: bool | None,
    error_code: str | None = None,
    http_status: int | None = None,
    request_id: str | None = None,
    **details: Any,
) -> dict[str, Any]:
    return {
        "success": success,
        "error_code": error_code,
        "http_status": http_status,
        "request_id": request_id,
        **details,
    }


def run_connection_tests(
    api_key: str | None = None,
    model: str | None = None,
    client_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    resolved_key = (api_key if api_key is not None else os.getenv("GROQ_API_KEY", "")).strip()
    resolved_model = (model if model is not None else os.getenv("GROQ_MODEL", "")).strip() or DEFAULT_MODEL
    display_model = "[redacted]" if resolved_key and resolved_key in resolved_model else resolved_model
    report: dict[str, Any] = {
        "provider": "groq",
        "sdk_available": Groq is not None,
        "api_key_available": _key_is_available(resolved_key),
        "model": display_model,
        "api_connection_success": None,
        "tests": {
            "api_authentication_and_model": _test_result(None),
            "chat_completion": _test_result(None),
        },
    }

    if Groq is None:
        report["tests"]["api_authentication_and_model"] = _test_result(
            False, "SDK_NOT_AVAILABLE", authentication_success=None, model_available=None
        )
        report["tests"]["chat_completion"] = _test_result(None, "SDK_NOT_AVAILABLE", status="skipped")
        return report

    if not report["api_key_available"]:
        report["tests"]["api_authentication_and_model"] = _test_result(
            False, "API_KEY_MISSING", authentication_success=None, model_available=None
        )
        report["tests"]["chat_completion"] = _test_result(None, "API_KEY_MISSING", status="skipped")
        report["local_setup_hint"] = (
            "Set GROQ_API_KEY in this shell or backend/.env. Vercel Production variables are not available locally."
        )
        return report

    factory = client_factory or Groq
    try:
        client = factory(
            api_key=resolved_key,
            timeout=REQUEST_TIMEOUT_SECONDS,
            max_retries=0,
        )
    except Exception as error:
        code = _error_code(error)
        status = _http_status(error)
        request_id = _request_id(error, resolved_key)
        report["api_connection_success"] = status is not None
        report["tests"]["api_authentication_and_model"] = _test_result(
            False,
            code,
            status,
            request_id,
            authentication_success=False if code == "AUTHENTICATION_ERROR" else None,
            model_available=None,
        )
        report["tests"]["chat_completion"] = _test_result(None, "PREREQUISITE_FAILED", status="skipped")
        return report

    try:
        model_response = client.models.list()
        model_ids = {getattr(item, "id", "") for item in getattr(model_response, "data", [])}
        model_available = resolved_model in model_ids
        request_id = _request_id(model_response, resolved_key)
        report["api_connection_success"] = True
        report["tests"]["api_authentication_and_model"] = _test_result(
            model_available,
            None if model_available else "MODEL_NOT_FOUND",
            _http_status(model_response),
            request_id,
            authentication_success=True,
            model_available=model_available,
        )
    except Exception as error:
        code = _error_code(error)
        status = _http_status(error)
        report["api_connection_success"] = status is not None
        report["tests"]["api_authentication_and_model"] = _test_result(
            False,
            code,
            status,
            _request_id(error, resolved_key),
            authentication_success=False if code in ("AUTHENTICATION_ERROR", "PERMISSION_ERROR") else None,
            model_available=None,
        )
        report["tests"]["chat_completion"] = _test_result(None, "PREREQUISITE_FAILED", status="skipped")
        return report

    if not model_available:
        report["tests"]["chat_completion"] = _test_result(None, "MODEL_NOT_FOUND", status="skipped")
        return report

    try:
        completion = client.chat.completions.create(
            model=resolved_model,
            messages=[
                {"role": "system", "content": "Jawab singkat dalam Bahasa Indonesia."},
                {"role": "user", "content": QUESTION},
            ],
            max_completion_tokens=160,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        choices = getattr(completion, "choices", [])
        message = choices[0].message if choices else None
        answer = getattr(message, "content", None) if message is not None else None
        answer = answer.strip() if isinstance(answer, str) else ""
        report["tests"]["chat_completion"] = _test_result(
            bool(answer),
            None if answer else "EMPTY_RESPONSE",
            _http_status(completion),
            _request_id(completion, resolved_key),
            answer_non_empty=bool(answer),
            answer_length=len(answer),
        )
    except Exception as error:
        report["tests"]["chat_completion"] = _test_result(
            False,
            _error_code(error),
            _http_status(error),
            _request_id(error, resolved_key),
            answer_non_empty=False,
        )

    return report


def main() -> int:
    if load_dotenv is not None:
        load_dotenv(dotenv_path=PROJECT_ROOT / "backend" / ".env", override=False)

    report = run_connection_tests()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    tests = report["tests"]
    passed = all(tests[name]["success"] is True for name in tests)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())