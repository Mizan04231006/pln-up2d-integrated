import asyncio
import json
import os
import tempfile
import unittest
import warnings
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from backend import main
from scripts import test_groq_connection as connection_test


class GroqConfigurationTests(unittest.TestCase):
    def test_health_reports_key_presence_and_model_without_exposing_key(self) -> None:
        api_key = "test-groq-key-not-for-display"
        model = "test-groq-model"

        with patch.dict(os.environ, {"GROQ_API_KEY": api_key, "GROQ_MODEL": model}):
            response = main.health()

        self.assertTrue(response["groq"]["configured"])
        self.assertEqual(response["groq"]["model"], model)
        self.assertNotIn(api_key, json.dumps(response))

    def test_missing_key_uses_fallback_and_default_model(self) -> None:
        with (
            patch.dict(os.environ, {"GROQ_API_KEY": "", "GROQ_MODEL": ""}),
            patch.object(main, "_GROQ_CONNECTION_TESTED", False),
            patch.object(main, "_GROQ_CONNECTION_STATUS", "not_tested"),
            patch.object(main, "_build_wita_time_context", wraps=main._build_wita_time_context) as time_context,
            self.assertLogs(main.logger, level="WARNING") as captured_logs,
        ):
            response = main.health()
            self.assertFalse(response["groq"]["configured"])
            self.assertEqual(response["groq"]["model"], main.DEFAULT_GROQ_MODEL)
            chat_response = asyncio.run(main.agent_chat(main.AgentRequest(message="test")))

        self.assertEqual(chat_response.source, "fallback")
        time_context.assert_called_once()
        self.assertIn("reason=API_KEY_MISSING", "\n".join(captured_logs.output))

    def test_missing_sdk_uses_fallback_with_specific_reason(self) -> None:
        with (
            patch.dict(os.environ, {"GROQ_API_KEY": "test-groq-key"}),
            patch.object(main, "Groq", None),
            self.assertLogs(main.logger, level="WARNING") as captured_logs,
        ):
            response = asyncio.run(main.agent_chat(main.AgentRequest(message="test")))

        self.assertEqual(response.source, "fallback")
        self.assertIn("reason=SDK_NOT_AVAILABLE", "\n".join(captured_logs.output))

    def test_environment_file_does_not_override_existing_environment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text(
                "GROQ_API_KEY=local-test-key\nGROQ_MODEL=local-test-model\n",
                encoding="utf-8",
            )

            with (
                patch.object(main, "BASE_DIR", Path(directory)),
                patch.dict(
                    os.environ,
                    {"GROQ_API_KEY": "production-test-key", "GROQ_MODEL": "production-test-model"},
                ),
            ):
                main._load_backend_environment()

                self.assertEqual(os.environ["GROQ_API_KEY"], "production-test-key")
                self.assertEqual(os.environ["GROQ_MODEL"], "production-test-model")

    def test_tool_args_parser_and_validator_reject_bad_inputs(self) -> None:
        self.assertEqual(main._parse_tool_args('{"horizon_jam":72}'), {"horizon_jam": 72})
        self.assertEqual(main._parse_tool_args(""), {})
        self.assertEqual(main._parse_tool_args("   "), {})
        self.assertEqual(main._validate_tool_args("get_prediksi_beban", {}), {})
        self.assertEqual(
            main._validate_tool_args("get_riwayat_gangguan", {"bulan": "Maret"}),
            {"bulan": "Maret"},
        )

        for invalid_json in ("{", "[]", "null", "72"):
            with self.subTest(invalid_json=invalid_json):
                with self.assertRaises(ValueError):
                    main._parse_tool_args(invalid_json)

        invalid_arguments = [
            ("get_ringkasan_keandalan", {"extra": 1}),
            ("get_prediksi_beban", {"horizon_jam": True}),
            ("get_prediksi_beban", {"horizon_jam": 169}),
            ("get_detail_penyulang", {"feeder_id": 42}),
            ("get_riwayat_gangguan", {"bulan": False}),
            ("get_riwayat_gangguan", {"bulan": 13}),
            ("get_riwayat_gangguan", {"unknown": "value"}),
            ("unknown_tool", {}),
        ]
        for tool_name, arguments in invalid_arguments:
            with self.subTest(tool_name=tool_name, arguments=arguments):
                with self.assertRaises(ValueError):
                    main._validate_tool_args(tool_name, arguments)

    def test_five_operational_questions_use_only_relevant_tools(self) -> None:
        scenarios = [
            ("Jelaskan apa itu PLN UP2D Balikpapan Integrated System.", None, {}),
            ("Berapa nilai SAIDI, SAIFI, dan CAIDI saat ini?", "get_ringkasan_keandalan", {}),
            ("Bagaimana kondisi penyulang Karang Joang?", "get_detail_penyulang", {"feeder_id": "Karang Joang"}),
            ("Tampilkan prediksi beban listrik 72 jam ke depan.", "get_prediksi_beban", {"horizon_jam": 72}),
            ("Tampilkan riwayat gangguan pada penyulang Klandasan.", "get_riwayat_gangguan", {"feeder_id": "Klandasan"}),
        ]

        for scenario_index, (prompt, expected_tool, arguments) in enumerate(scenarios):
            with self.subTest(prompt=prompt):
                tool_call_id = f"mock-tool-{scenario_index}"
                requests: list[dict[str, object]] = []

                class MockGroqClient:
                    def __init__(self, *, api_key: str) -> None:
                        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

                    def create(self, **kwargs: object) -> object:
                        requests.append(kwargs)
                        messages = kwargs["messages"]
                        tool_messages = [message for message in messages if message["role"] == "tool"]
                        if tool_messages:
                            result = json.loads(tool_messages[-1]["content"])
                            content = f"Data backend diterima: {', '.join(result.keys())}."
                            return SimpleNamespace(
                                choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=None))]
                            )
                        if expected_tool is None:
                            return SimpleNamespace(
                                choices=[
                                    SimpleNamespace(
                                        message=SimpleNamespace(
                                            content="Sistem mengintegrasikan data keandalan dan forecasting.",
                                            tool_calls=None,
                                        )
                                    )
                                ]
                            )
                        call = SimpleNamespace(
                            id=tool_call_id,
                            function=SimpleNamespace(
                                name=expected_tool,
                                arguments=json.dumps(arguments),
                            ),
                        )
                        return SimpleNamespace(
                            choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[call]))]
                        )

                with (
                    patch.dict(os.environ, {"GROQ_API_KEY": "test-groq-key", "GROQ_MODEL": "test-model"}),
                    patch.object(main, "Groq", MockGroqClient),
                    patch.object(main, "_GROQ_CONNECTION_TESTED", False),
                    patch.object(main, "_GROQ_CONNECTION_STATUS", "not_tested"),
                ):
                    with warnings.catch_warnings():
                        warnings.filterwarnings(
                            "ignore",
                            message="X does not have valid feature names, but MinMaxScaler was fitted with feature names",
                        )
                        response = asyncio.run(main.agent_chat(main.AgentRequest(message=prompt)))

                self.assertEqual(response.source, "groq:test-model")
                self.assertEqual(response.tool_traces[0]["tool"] if expected_tool else None, expected_tool)
                if expected_tool is None:
                    self.assertEqual(len(requests), 1)
                    self.assertEqual(response.tool_traces, [])
                    continue

                self.assertEqual(len(requests), 2)
                self.assertEqual(requests[0]["messages"][0]["content"], main.AGENT_SYSTEM_PROMPT)
                available_tools = {item["function"]["name"] for item in requests[0]["tools"]}
                self.assertIn(expected_tool, available_tools)
                assistant_message, tool_message = requests[1]["messages"][-2:]
                self.assertEqual(assistant_message["tool_calls"][0]["id"], tool_call_id)
                self.assertEqual(tool_message["role"], "tool")
                self.assertEqual(tool_message["tool_call_id"], tool_call_id)
                self.assertEqual(response.tool_traces[0]["args"], arguments)

                result = json.loads(tool_message["content"])
                if expected_tool == "get_ringkasan_keandalan":
                    self.assertTrue({"saidiH", "saifi", "caidiH"}.issubset(result["summary"]))
                    self.assertIn("monthly", result)
                    self.assertNotIn("perFeeder", result)
                    self.assertLess(len(json.dumps(result).encode()), 5_000)
                elif expected_tool == "get_detail_penyulang":
                    self.assertIn("Karang Joang", result["error"])
                    self.assertFalse(response.tool_traces[0]["data_available"])
                elif expected_tool == "get_prediksi_beban":
                    self.assertEqual(result["summary"]["horizon"], 72)
                elif expected_tool == "get_riwayat_gangguan":
                    self.assertIn("Klandasan", result["error"])
                    self.assertFalse(response.tool_traces[0]["data_available"])

    def test_tool_schemas_match_required_and_optional_dispatch_parameters(self) -> None:
        schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in main.AGENT_TOOLS}
        self.assertEqual(
            set(schemas),
            {
                "get_prediksi_beban",
                "get_ringkasan_keandalan",
                "get_detail_penyulang",
                "get_riwayat_gangguan",
                "get_waktu_sekarang",
            },
        )
        for schema in schemas.values():
            self.assertEqual(schema["type"], "object")
            self.assertFalse(schema["additionalProperties"])

        self.assertEqual(schemas["get_ringkasan_keandalan"]["properties"], {})
        self.assertEqual(
            schemas["get_prediksi_beban"]["properties"]["horizon_jam"]["minimum"],
            1,
        )
        self.assertNotIn("horizon_jam", schemas["get_prediksi_beban"].get("required", []))
        self.assertEqual(schemas["get_detail_penyulang"]["required"], ["feeder_id"])
        self.assertNotIn("required", schemas["get_riwayat_gangguan"])
        self.assertEqual(
            set(schemas["get_riwayat_gangguan"]["properties"]),
            {"feeder_id", "bulan"},
        )
        self.assertEqual(schemas["get_waktu_sekarang"]["properties"], {})

    def test_wita_clock_converts_utc_and_formats_iso_offset(self) -> None:
        class FixedDateTime:
            @staticmethod
            def now(tz: object = None) -> datetime:
                self.assertEqual(tz, timezone.utc)
                return datetime(2026, 12, 8, 9, 21, tzinfo=timezone.utc)

        with patch.object(main, "datetime", FixedDateTime):
            result = main._wita_datetime_result()

        self.assertEqual(result["date"], "2026-12-08")
        self.assertEqual(result["time"], "17:21:00")
        self.assertEqual(result["day"], "Selasa")
        self.assertEqual(result["timezone"], "Asia/Makassar")
        self.assertEqual(result["timezone_label"], "WITA")
        self.assertEqual(result["utc_offset"], "+08:00")
        self.assertEqual(result["datetime_iso"], "2026-12-08T17:21:00+08:00")

    def test_waktu_tool_returns_backend_clock(self) -> None:
        fixed_time = datetime(2026, 12, 8, 17, 21, tzinfo=main.WITA)
        with patch.object(main, "get_current_wita_datetime", return_value=fixed_time):
            result = main._execute_agent_tool("get_waktu_sekarang", {})

        self.assertEqual(result["time"], "17:21:00")
        self.assertEqual(result["utc_offset"], "+08:00")
        self.assertEqual(main._summarize_tool_result("get_waktu_sekarang", result), "Selasa 2026-12-08 17:21:00 WITA")

    def test_dynamic_time_context_is_recomputed_for_each_chat_request(self) -> None:
        first_time = datetime(2026, 12, 8, 17, 21, tzinfo=main.WITA)
        second_time = datetime(2026, 12, 8, 17, 22, tzinfo=main.WITA)
        contexts: list[str] = []

        class ContextCaptureGroq:
            def __init__(self, *, api_key: str) -> None:
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

            def create(self, **kwargs: object) -> object:
                contexts.append(kwargs["messages"][1]["content"])
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="Jawaban", tool_calls=None))]
                )

        with (
            patch.dict(os.environ, {"GROQ_API_KEY": "test-groq-key", "GROQ_MODEL": "test-model"}),
            patch.object(main, "Groq", ContextCaptureGroq),
            patch.object(main, "get_current_wita_datetime", side_effect=[first_time, second_time]),
        ):
            asyncio.run(main.agent_chat(main.AgentRequest(message="Jelaskan sistem")))
            asyncio.run(main.agent_chat(main.AgentRequest(message="Jelaskan sistem")))

        self.assertEqual(len(contexts), 2)
        self.assertIn("17:21:00", contexts[0])
        self.assertIn("17:22:00", contexts[1])

    def test_five_time_questions_force_time_tool_and_return_groq_source(self) -> None:
        prompts = [
            "Jam berapa sekarang?",
            "Hari ini tanggal berapa?",
            "Sekarang hari apa?",
            "Apakah sekarang sudah pukul 17:00 WITA?",
            "Berapa jam sekarang di Balikpapan?",
        ]
        fixed_time = datetime(2026, 12, 8, 17, 21, tzinfo=main.WITA)

        for prompt in prompts:
            with self.subTest(prompt=prompt):
                calls: list[dict[str, object]] = []

                class TimeToolGroq:
                    def __init__(self, *, api_key: str) -> None:
                        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

                    def create(self, **kwargs: object) -> object:
                        calls.append(kwargs)
                        tool_messages = [message for message in kwargs["messages"] if message["role"] == "tool"]
                        if tool_messages:
                            payload = json.loads(tool_messages[-1]["content"])
                            answer = (
                                f"Backend: {payload['day']}, {payload['date']}, "
                                f"{payload['time']} {payload['timezone_label']}."
                            )
                            return SimpleNamespace(
                                choices=[SimpleNamespace(message=SimpleNamespace(content=answer, tool_calls=None))]
                            )
                        tool_call = SimpleNamespace(
                            id="time-tool-call",
                            function=SimpleNamespace(name="get_waktu_sekarang", arguments="{}"),
                        )
                        return SimpleNamespace(
                            choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tool_call]))]
                        )

                with (
                    patch.dict(os.environ, {"GROQ_API_KEY": "test-groq-key", "GROQ_MODEL": "test-model"}),
                    patch.object(main, "Groq", TimeToolGroq),
                    patch.object(main, "get_current_wita_datetime", return_value=fixed_time),
                ):
                    response = asyncio.run(main.agent_chat(main.AgentRequest(message=prompt)))

                self.assertEqual(response.source, "groq:test-model")
                self.assertEqual(response.tool_traces[0]["tool"], "get_waktu_sekarang")
                self.assertEqual(response.tool_traces[0]["status"], "executed")
                self.assertIn("17:21:00 WITA", response.answer)
                self.assertEqual(calls[0]["tool_choice"], {
                    "type": "function",
                    "function": {"name": "get_waktu_sekarang"},
                })
                self.assertEqual(calls[1]["tool_choice"], "auto")

    def test_csv_forecast_fallback_uses_wita_hour_without_changing_values(self) -> None:
        fixed_time = datetime(2026, 12, 8, 17, 21, tzinfo=main.WITA)
        with (
            patch.object(main, "get_current_wita_datetime", return_value=fixed_time),
            patch.object(main, "FORECAST_POINTS", [{"hour": "x", "beban_mw": 12.5}]),
        ):
            result = main._expand_csv_forecast(1)

        self.assertEqual(result, [{"hour": "18:00", "beban_mw": 12.5}])

    def test_detail_and_history_dispatch_resolve_names_in_active_master(self) -> None:
        feeder_id, feeder = next(
            (feeder_id, feeder)
            for feeder_id, feeder in main.FEEDER_MAP.items()
            if feeder.get("name")
        )

        detail = main._execute_agent_tool("get_detail_penyulang", {"feeder_id": feeder["name"]})
        history = main._execute_agent_tool(
            "get_riwayat_gangguan",
            {"feeder_id": feeder["name"], "bulan": 10},
        )

        self.assertEqual(detail["feeder"]["id"], feeder_id)
        self.assertEqual(history["filter"]["feeder_id"], feeder_id)
        self.assertEqual(history["filter"]["bulan"], 10)

    def test_client_uses_environment_key_without_leaking_it_to_response_or_logs(self) -> None:
        api_key = "test-groq-key-not-for-display"
        client_keys: list[str] = []

        class FailingGroqClient:
            def __init__(self, *, api_key: str) -> None:
                client_keys.append(api_key)
                raise RuntimeError(f"provider error containing {api_key}")

        with (
            patch.dict(os.environ, {"GROQ_API_KEY": api_key, "GROQ_MODEL": "test-groq-model"}),
            patch.object(main, "Groq", FailingGroqClient),
            self.assertLogs(main.logger, level="ERROR") as captured_logs,
        ):
            response = asyncio.run(main.agent_chat(main.AgentRequest(message="test")))

        self.assertEqual(client_keys, [api_key])
        self.assertNotIn(api_key, response.model_dump_json())
        self.assertNotIn(api_key, "\n".join(captured_logs.output))

    def test_status_endpoint_does_not_make_a_groq_request(self) -> None:
        api_key = "test-groq-key-not-for-display"
        with (
            patch.dict(os.environ, {"GROQ_API_KEY": api_key, "GROQ_MODEL": "test-groq-model"}),
            patch.object(main, "_GROQ_CONNECTION_TESTED", False),
            patch.object(main, "_GROQ_CONNECTION_STATUS", "not_tested"),
            patch.object(main, "Groq") as groq_client,
        ):
            response = TestClient(main.app).get("/api/agent/status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "provider": "groq",
                "sdk_available": True,
                "api_key_configured": True,
                "model": "test-groq-model",
                "configured": True,
                "connection_tested": False,
                "connection_status": "not_tested",
            },
        )
        self.assertNotIn(api_key, response.text)
        groq_client.assert_not_called()

    def test_successful_chat_uses_sdk_model_and_preserves_system_prompt(self) -> None:
        api_key = "test-groq-key"
        calls: list[dict[str, object]] = []
        client_keys: list[str] = []
        responses = [
            SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Jawaban Groq", tool_calls=None))]
            )
        ]
        fake_groq = self._fake_groq_client(responses, calls, client_keys)

        with (
            patch.dict(os.environ, {"GROQ_API_KEY": api_key, "GROQ_MODEL": "openai/gpt-oss-120b"}),
            patch.object(main, "Groq", fake_groq),
            patch.object(main, "_GROQ_CONNECTION_TESTED", False),
            patch.object(main, "_GROQ_CONNECTION_STATUS", "not_tested"),
        ):
            response = asyncio.run(main.agent_chat(main.AgentRequest(message="Ringkas kondisi sistem")))
            status = main.agent_status()

        self.assertEqual(client_keys, [api_key])
        self.assertEqual(calls[0]["model"], "openai/gpt-oss-120b")
        self.assertEqual(calls[0]["messages"][0]["content"], main.AGENT_SYSTEM_PROMPT)
        self.assertEqual(response.answer, "Jawaban Groq")
        self.assertEqual(response.source, "groq:openai/gpt-oss-120b")
        self.assertTrue(status["connection_tested"])
        self.assertEqual(status["connection_status"], "connected")

    def test_empty_model_response_uses_fallback_and_logs_reason(self) -> None:
        responses = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="  ", tool_calls=None))])
        ]
        fake_groq = self._fake_groq_client(responses, [], [])

        with (
            patch.dict(os.environ, {"GROQ_API_KEY": "test-groq-key"}),
            patch.object(main, "Groq", fake_groq),
            self.assertLogs(main.logger, level="WARNING") as captured_logs,
        ):
            response = asyncio.run(main.agent_chat(main.AgentRequest(message="test")))

        self.assertEqual(response.source, "fallback")
        self.assertIn("reason=EMPTY_RESPONSE", "\n".join(captured_logs.output))

    def test_sdk_errors_are_classified(self) -> None:
        request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
        cases = [
            (main.groq_sdk.APITimeoutError(request), "REQUEST_TIMEOUT"),
            (main.groq_sdk.APIConnectionError(request=request), "CONNECTION_ERROR"),
            (
                main.groq_sdk.AuthenticationError(
                    "authentication failed",
                    response=httpx.Response(401, request=request),
                    body=None,
                ),
                "AUTHENTICATION_ERROR",
            ),
            (
                main.groq_sdk.NotFoundError(
                    "model not found",
                    response=httpx.Response(404, request=request),
                    body=None,
                ),
                "MODEL_NOT_FOUND",
            ),
            (
                main.groq_sdk.RateLimitError(
                    "rate limited",
                    response=httpx.Response(429, request=request),
                    body=None,
                ),
                "RATE_LIMIT",
            ),
            (RuntimeError("unexpected provider failure"), "GROQ_API_ERROR"),
        ]

        for error, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                self.assertEqual(main._classify_groq_error(error), expected_reason)

    def test_timeout_falls_back_and_records_request_attempt(self) -> None:
        request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
        timeout_error = main.groq_sdk.APITimeoutError(request)
        fake_groq = self._fake_groq_client([], [], [], raised_error=timeout_error)

        with (
            patch.dict(os.environ, {"GROQ_API_KEY": "test-groq-key"}),
            patch.object(main, "Groq", fake_groq),
            patch.object(main, "_GROQ_CONNECTION_TESTED", False),
            patch.object(main, "_GROQ_CONNECTION_STATUS", "not_tested"),
            self.assertLogs(main.logger, level="ERROR") as captured_logs,
        ):
            response = asyncio.run(main.agent_chat(main.AgentRequest(message="test")))
            status = main.agent_status()

        self.assertEqual(response.source, "fallback")
        self.assertIn("reason=REQUEST_TIMEOUT", "\n".join(captured_logs.output))
        self.assertTrue(status["connection_tested"])
        self.assertEqual(status["connection_status"], "request_timeout")

    def test_tool_call_trace_records_only_execution_result(self) -> None:
        tool_call = SimpleNamespace(
            id="tool-call-1",
            function=SimpleNamespace(name="get_ringkasan_keandalan", arguments="{}"),
        )
        responses = [
            SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tool_call]))]
            ),
            SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Ringkasan siap", tool_calls=None))]
            ),
        ]
        calls: list[dict[str, object]] = []
        fake_groq = self._fake_groq_client(responses, calls, [])

        with (
            patch.dict(os.environ, {"GROQ_API_KEY": "test-groq-key", "GROQ_MODEL": ""}),
            patch.object(main, "Groq", fake_groq),
            patch.object(main, "_execute_agent_tool", return_value={"summary": "data"}),
            patch.object(main, "_summarize_tool_result", return_value="summary: ok"),
        ):
            response = asyncio.run(main.agent_chat(main.AgentRequest(message="Ringkas")))

        self.assertEqual(response.source, f"groq:{main.DEFAULT_GROQ_MODEL}")
        self.assertEqual(len(calls), 2)
        self.assertEqual(response.tool_traces[0]["tool"], "get_ringkasan_keandalan")
        self.assertEqual(response.tool_traces[0]["status"], "executed")

    def test_tool_execution_error_has_specific_fallback_reason(self) -> None:
        tool_call = SimpleNamespace(
            id="tool-call-1",
            function=SimpleNamespace(name="unknown_tool", arguments="{}"),
        )
        responses = [
            SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tool_call]))]
            )
        ]
        fake_groq = self._fake_groq_client(responses, [], [])

        with (
            patch.dict(os.environ, {"GROQ_API_KEY": "test-groq-key"}),
            patch.object(main, "Groq", fake_groq),
            self.assertLogs(main.logger, level="ERROR") as captured_logs,
        ):
            response = asyncio.run(main.agent_chat(main.AgentRequest(message="test")))

        self.assertEqual(response.source, "fallback")
        self.assertEqual(response.tool_traces[0]["status"], "error")
        self.assertIn("reason=TOOL_CALL_ERROR", "\n".join(captured_logs.output))

    def test_tool_iteration_limit_stops_after_three_rounds(self) -> None:
        responses = []
        for index in range(3):
            call = SimpleNamespace(
                id=f"tool-call-{index}",
                function=SimpleNamespace(name="get_ringkasan_keandalan", arguments="{}"),
            )
            responses.append(
                SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[call]))]
                )
            )
        calls: list[dict[str, object]] = []
        fake_groq = self._fake_groq_client(responses, calls, [])

        with (
            patch.dict(os.environ, {"GROQ_API_KEY": "test-groq-key"}),
            patch.object(main, "Groq", fake_groq),
            patch.object(main, "_execute_agent_tool", return_value={"summary": {}}),
            patch.object(main, "_summarize_tool_result", return_value="summary: ok"),
            self.assertLogs(main.logger, level="WARNING") as captured_logs,
        ):
            response = asyncio.run(main.agent_chat(main.AgentRequest(message="Ringkas")))

        self.assertEqual(len(calls), 3)
        self.assertEqual(len(response.tool_traces), 3)
        self.assertEqual(response.source, "fallback")
        self.assertIn("reason=EMPTY_RESPONSE", "\n".join(captured_logs.output))

    def test_connection_script_runs_two_mocked_requests_without_leaking_key(self) -> None:
        api_key = "test-groq-key-not-for-display"
        model = "test-model"
        calls: list[dict[str, object]] = []
        client_settings: list[dict[str, object]] = []

        class FakeGroqClient:
            def __init__(self, *, api_key: str, timeout: float, max_retries: int) -> None:
                client_settings.append({"api_key": api_key, "timeout": timeout, "max_retries": max_retries})
                self.models = SimpleNamespace(
                    list=lambda: SimpleNamespace(data=[SimpleNamespace(id=model)], _request_id="req-model-list")
                )
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

            def create(self, **kwargs: object) -> object:
                calls.append(kwargs)
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="Jawaban mock yang tidak kosong"))],
                    _request_id="req-chat-completion",
                )

        report = connection_test.run_connection_tests(
            api_key=api_key,
            model=model,
            client_factory=FakeGroqClient,
        )

        self.assertTrue(report["api_key_available"])
        self.assertTrue(report["api_connection_success"])
        self.assertTrue(report["tests"]["api_authentication_and_model"]["success"])
        self.assertTrue(report["tests"]["chat_completion"]["success"])
        self.assertEqual(report["tests"]["api_authentication_and_model"]["request_id"], "req-model-list")
        self.assertEqual(report["tests"]["chat_completion"]["request_id"], "req-chat-completion")
        self.assertEqual(len(calls), 1)
        self.assertEqual(client_settings[0]["max_retries"], 0)
        self.assertLessEqual(client_settings[0]["timeout"], 20)
        self.assertNotIn(api_key, json.dumps(report))

    def test_connection_script_does_not_infer_success_from_key_alone(self) -> None:
        client_factory_calls: list[bool] = []

        def unexpected_client(**kwargs: object) -> object:
            client_factory_calls.append(True)
            raise AssertionError("client must not be constructed without a key")

        report = connection_test.run_connection_tests(
            api_key="",
            model="test-model",
            client_factory=unexpected_client,
        )

        self.assertFalse(report["api_key_available"])
        self.assertIsNone(report["api_connection_success"])
        self.assertEqual(report["tests"]["api_authentication_and_model"]["error_code"], "API_KEY_MISSING")
        self.assertEqual(client_factory_calls, [])

    @staticmethod
    def _fake_groq_client(
        responses: list[object],
        calls: list[dict[str, object]],
        client_keys: list[str],
        raised_error: Exception | None = None,
    ) -> type:
        class FakeGroqClient:
            def __init__(self, *, api_key: str) -> None:
                client_keys.append(api_key)
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

            def create(self, **kwargs: object) -> object:
                calls.append(kwargs)
                if raised_error is not None:
                    raise raised_error
                return responses.pop(0)

        return FakeGroqClient


if __name__ == "__main__":
    unittest.main()