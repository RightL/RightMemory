from __future__ import annotations

from dataclasses import replace
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

from rightmemory.config import (
    AgentCliConfig,
    DecisionRetrieveConfig,
    EmbeddingRetrieveConfig,
    RuntimeConfig,
    load_config,
)
from rightmemory.embedding_retrieval import EmbeddingRetriever, ModelInfo
from rightmemory.profiles import _profile_seed_config
from rightmemory.retrieval_decision import (
    DecisionServiceClient,
    DecisionServiceError,
    RetrievalDecider,
    decision_endpoint,
)
from rightmemory.retrieval_index import RetrievalCorpus, RetrievalEntry
from rightmemory.retrieve_selection import NO_STRONG_MATCH
from rightmemory.runtime import RightMemoryRuntime
from rightmemory.session import MessageSessionStore
from tests import test_retrieve_selection


class FakeEmbeddingClient:
    def __init__(self) -> None:
        self.query_count = 0

    def info(self) -> ModelInfo:
        return ModelInfo("embedding-one", "reranker-one", 2, 125, 8)

    def embed(self, texts, *, query, info):
        if query:
            self.query_count += len(texts)
        return [[1.0, 0.0] for _ in texts]

    def rerank(self, query, documents, info):
        return list(range(len(documents)))


class DecisionConfigurationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def load(self, extra: str = "") -> RuntimeConfig:
        (self.root / "rightmemory.toml").write_text(
            '[retrieve]\nbackend="embedding"\n[retrieve.embedding]\nurl="http://localhost:8766"\n' + extra,
            encoding="utf-8",
        )
        return load_config("retrieve", self.root)

    def test_decision_is_opt_in_and_uses_defaults(self) -> None:
        self.assertIsNone(self.load().retrieve_decision)
        config = self.load('[retrieve.decision]\nurl="http://127.0.0.1:8788/"\n')
        self.assertEqual(
            config.retrieve_decision,
            DecisionRetrieveConfig(url="http://127.0.0.1:8788", threshold=0.2, timeout_seconds=30.0),
        )

    def test_decision_accepts_optional_fields_and_hides_api_key_in_repr(self) -> None:
        config = self.load(
            '[retrieve.decision]\n'
            'url="https://decision.example/proxy/v1/systemone"\n'
            'api_key="secret-token"\n'
            'model="decision-v1"\n'
            'threshold=0.35\n'
            'timeout_seconds=12.5\n'
        )
        self.assertEqual(
            config.retrieve_decision,
            DecisionRetrieveConfig(
                url="https://decision.example/proxy/v1/systemone",
                api_key="secret-token",
                model="decision-v1",
                threshold=0.35,
                timeout_seconds=12.5,
            ),
        )
        self.assertNotIn("secret-token", repr(config.retrieve_decision))

    def test_invalid_decision_configuration_is_rejected(self) -> None:
        for extra in (
            'decision=3\n',
            '[retrieve.decision]\n',
            '[retrieve.decision]\nurl="file:///model"\n',
            '[retrieve.decision]\nurl="http://user:pass@localhost:8788"\n',
            '[retrieve.decision]\nurl="http://localhost:8788?x=1"\n',
            '[retrieve.decision]\nurl="http://localhost:99999"\n',
            '[retrieve.decision]\nurl="http://localhost:8788"\nthreshold=0\n',
            '[retrieve.decision]\nurl="http://localhost:8788"\nthreshold=-0.1\n',
            '[retrieve.decision]\nurl="http://localhost:8788"\nthreshold=1.1\n',
            '[retrieve.decision]\nurl="http://localhost:8788"\nthreshold=true\n',
            '[retrieve.decision]\nurl="http://localhost:8788"\nthreshold=nan\n',
            '[retrieve.decision]\nurl="http://localhost:8788"\ntimeout_seconds=0\n',
            '[retrieve.decision]\nurl="http://localhost:8788"\ntimeout_seconds=false\n',
            '[retrieve.decision]\nurl="http://localhost:8788"\napi_key=""\n',
            '[retrieve.decision]\nurl="http://localhost:8788"\nmodel="  "\n',
            '[retrieve.decision]\nurl="http://localhost:8788"\nextra_key=1\n',
        ):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.load(extra)
        (self.root / "rightmemory.toml").write_text(
            '[retrieve]\nbackend="agent"\n[retrieve.decision]\nurl="http://localhost:8788"\n',
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            load_config("retrieve", self.root)

    def test_preserves_fallback_and_profile_seed_and_doctor_reset(self) -> None:
        config = self.load(
            '[retrieve.agent_cli]\nprovider="codex"\nmodel="test-model"\nreasoning_effort="high"\n'
            '[retrieve.decision]\nurl="http://localhost:8788"\nthreshold=0.25\n'
        )
        self.assertEqual(config.agent_cli, AgentCliConfig("codex", "test-model", "high"))
        self.assertEqual(config.retrieve_decision.threshold, 0.25)

        settings = {
            "backend": "embedding",
            "embedding": {"url": "http://localhost:8766"},
            "decision": {"url": "http://localhost:8788", "threshold": 0.25},
            "max_output_chars": 15000,
        }
        self.assertEqual(_profile_seed_config({"retrieve": settings})["retrieve"], settings)

        from rightmemory.doctor import _load_agent_cli_configs

        cli = RuntimeConfig(role="retrieve", runtime_mode="cli-agent", agent_cli=AgentCliConfig("codex"))
        embedding = replace(
            cli,
            retrieve_backend="embedding",
            embedding=EmbeddingRetrieveConfig("http://localhost:8766"),
            retrieve_decision=DecisionRetrieveConfig("http://localhost:8788"),
        )
        with patch(
            "rightmemory.doctor.load_config",
            side_effect=lambda role, **kw: embedding if role == "retrieve" else replace(cli, role=role),
        ):
            configs = _load_agent_cli_configs([])
        self.assertEqual(configs["retrieve"], cli)


class DecisionProtocolTests(unittest.TestCase):
    def test_decision_endpoint_normalizes_base_and_explicit_paths(self) -> None:
        self.assertEqual(decision_endpoint("http://127.0.0.1:8788"), "http://127.0.0.1:8788/v1/systemone")
        self.assertEqual(decision_endpoint("http://127.0.0.1:8788/"), "http://127.0.0.1:8788/v1/systemone")
        self.assertEqual(
            decision_endpoint("http://127.0.0.1:8788/v1"),
            "http://127.0.0.1:8788/v1/systemone",
        )
        self.assertEqual(
            decision_endpoint("http://127.0.0.1:8788/v1/"),
            "http://127.0.0.1:8788/v1/systemone",
        )
        self.assertEqual(
            decision_endpoint("http://127.0.0.1:8788/v1/systemone"),
            "http://127.0.0.1:8788/v1/systemone",
        )
        self.assertEqual(
            decision_endpoint("http://127.0.0.1:8788/compatible-mode/v1/systemone/"),
            "http://127.0.0.1:8788/compatible-mode/v1/systemone",
        )
        self.assertEqual(
            decision_endpoint("https://proxy.example/decision"),
            "https://proxy.example/decision/v1/systemone",
        )

    def test_http_roundtrip_auth_model_and_redirect_rejection(self) -> None:
        received: list[dict] = []
        mode = {"behavior": "ok"}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append({
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": body,
                })
                behavior = mode["behavior"]
                if behavior == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1/other")
                    self.end_headers()
                    return
                if behavior == "error":
                    raw = json.dumps({"error": "overloaded"}).encode("utf-8")
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                raw = json.dumps({"answers": {"helpful": {"type": "noul", "noul": 0.75}}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base_url = f"http://127.0.0.1:{server.server_port}"

        client = DecisionServiceClient(DecisionRetrieveConfig(base_url, api_key="tok", model="m1"))
        self.assertAlmostEqual(client.score_helpful("q", "entry text"), 0.75)
        self.assertEqual(received[-1]["path"], "/v1/systemone")
        self.assertEqual(received[-1]["auth"], "Bearer tok")
        self.assertEqual(received[-1]["body"]["model"], "m1")
        self.assertEqual(received[-1]["body"]["state"], {"query": "q", "candidate_memory": "entry text"})

        plain = DecisionServiceClient(DecisionRetrieveConfig(base_url))
        self.assertAlmostEqual(plain.score_helpful("q", "entry text"), 0.75)
        self.assertIsNone(received[-1]["auth"])
        self.assertNotIn("model", received[-1]["body"])

        mode["behavior"] = "redirect"
        with self.assertRaises(DecisionServiceError):
            client.score_helpful("q", "entry text")

        mode["behavior"] = "error"
        with self.assertRaisesRegex(DecisionServiceError, "HTTP 503: overloaded"):
            client.score_helpful("q", "entry text")

    def test_invalid_responses_and_transport_errors_raise_decision_service_error(self) -> None:
        client = DecisionServiceClient(DecisionRetrieveConfig("http://127.0.0.1:8788"))
        for bad in (
            {},
            {"answers": []},
            {"answers": {}},
            {"answers": {"helpful": {}}},
            {"answers": {"helpful": {"noul": True}}},
            {"answers": {"helpful": {"noul": "0.5"}}},
            {"answers": {"helpful": {"noul": float("nan")}}},
            {"answers": {"helpful": {"noul": float("inf")}}},
            {"answers": {"helpful": {"noul": -0.01}}},
            {"answers": {"helpful": {"noul": 1.01}}},
        ):
            with self.subTest(bad=bad), patch.object(client, "_request", return_value=bad), \
                    self.assertRaises(DecisionServiceError):
                client.score_helpful("query", "candidate")

        for error in (TimeoutError(), URLError("offline"), IncompleteRead(b"partial")):
            with self.subTest(error=error), patch.object(client.opener, "open", side_effect=error), \
                    self.assertRaises(DecisionServiceError):
                client.score_helpful("query", "candidate")


class DecisionRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = test_retrieve_selection.RetrieveSelectionRendererTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.embedding_config = EmbeddingRetrieveConfig("http://127.0.0.1:8766")
        self.decision_config = DecisionRetrieveConfig("http://127.0.0.1:8788", threshold=0.2)

    def test_filters_candidates_renders_only_kept_and_traces(self) -> None:
        traces: list[tuple[str, dict]] = []
        retriever = EmbeddingRetriever(
            self.root,
            self.root,
            self.embedding_config,
            max_output_chars=100000,
            decision=self.decision_config,
            trace_event=lambda name, **fields: traces.append((name, fields)),
        )
        retriever.client = FakeEmbeddingClient()
        scores = {"project-fact": 0.9, "child-fact": 0.2, "detail-fact": 0.19}

        def score_helpful(query: str, text: str) -> float:
            for key, value in scores.items():
                if f"`{key}`" in text:
                    return value
            return 0.01

        retriever.decision.client = Mock()
        retriever.decision.client.score_helpful.side_effect = score_helpful
        result = retriever.retrieve("Find project facts")
        self.assertEqual([entry.key for entry in result.entries], ["project-fact", "child-fact"])
        self.assertIn("`project-fact`", result.text)
        self.assertIn("`child-fact`", result.text)
        self.assertNotIn("`detail-fact`", result.text)
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0][0], "retrieval_decision_finished")
        self.assertEqual(traces[0][1]["evaluated_count"], 10)
        self.assertEqual(traces[0][1]["kept_count"], 2)

    def test_zero_kept_returns_no_strong_match_and_skips_codex_filter(self) -> None:
        config = RuntimeConfig(
            role="retrieve",
            memory_root=self.root,
            retrieve_backend="embedding",
            embedding=self.embedding_config,
            retrieve_decision=self.decision_config,
            retrieve_filter=AgentCliConfig("codex", "gpt-6-luna", "low"),
        )
        codex_filter = Mock()
        with patch("rightmemory.retrieval_filter.RetrievalFilter", return_value=codex_filter), \
                patch.object(RightMemoryRuntime, "_pull_file_views_for_retrieve"), \
                patch.object(RightMemoryRuntime, "_finish_retrieve_sync"):
            runtime = RightMemoryRuntime(config, codex_runner=Mock())
            self.addCleanup(runtime.cleanup)
            runtime._embedding_retriever.client = FakeEmbeddingClient()
            runtime._embedding_retriever.decision.client = Mock()
            runtime._embedding_retriever.decision.client.score_helpful.return_value = 0.05
            output = runtime.run_session_turn("silent", "Unrelated query")
        self.assertEqual(output, NO_STRONG_MATCH)
        codex_filter.run.assert_not_called()
        history = MessageSessionStore(self.root, "retrieve-embedding").paths("silent").history
        state = json.loads(history.read_text(encoding="utf-8"))
        self.assertEqual(state["entries"], {})

    def test_empty_corpus_skips_decision_service_and_keeps_empty_message(self) -> None:
        retriever = EmbeddingRetriever(
            self.root,
            self.root,
            self.embedding_config,
            max_output_chars=100000,
            decision=self.decision_config,
        )
        retriever.client = FakeEmbeddingClient()
        retriever.decision.client = Mock()
        with patch("rightmemory.embedding_retrieval.build_retrieval_corpus", return_value=RetrievalCorpus((), "empty")):
            result = retriever.retrieve("Find context")
        self.assertEqual(result.entries, ())
        self.assertNotEqual(result.text, NO_STRONG_MATCH)
        retriever.decision.client.score_helpful.assert_not_called()

    def test_source_change_during_decision_retries_once(self) -> None:
        retriever = EmbeddingRetriever(
            self.root,
            self.root,
            self.embedding_config,
            max_output_chars=100000,
            decision=self.decision_config,
        )
        retriever.client = FakeEmbeddingClient()
        calls = 0

        def filter_entries(query: str, entries: list[RetrievalEntry]) -> list[RetrievalEntry]:
            nonlocal calls
            calls += 1
            if calls == 1:
                path = self.root / "MEMORY_SKILL_review-skill.md"
                path.write_text(path.read_text(encoding="utf-8") + "\nChanged.\n", encoding="utf-8")
            return entries[:1]

        with patch.object(retriever.decision, "filter_entries", side_effect=filter_entries):
            result = retriever.retrieve("Find context")
        self.assertEqual(calls, 2)
        self.assertEqual(len(result.entries), 1)

    def test_decision_failure_without_fallback_errors_visibly_and_never_returns_unfiltered(self) -> None:
        config = RuntimeConfig(
            role="retrieve",
            memory_root=self.root,
            retrieve_backend="embedding",
            embedding=self.embedding_config,
            retrieve_decision=self.decision_config,
            debug_trace=True,
        )
        with patch.object(RightMemoryRuntime, "_pull_file_views_for_retrieve"), \
                patch.object(RightMemoryRuntime, "_finish_retrieve_sync"):
            runtime = RightMemoryRuntime(config)
            self.addCleanup(runtime.cleanup)
            runtime._embedding_retriever.client = FakeEmbeddingClient()
            client = runtime._embedding_retriever.decision.client
            with patch.object(client.opener, "open", side_effect=TimeoutError("sensitive error detail")), \
                    self.assertRaises(DecisionServiceError):
                runtime.run_session_turn("decision-down", "Find context")
        trace = self.root / ".runtime" / "debug" / "retrieve" / "decision-down.jsonl"
        failure = json.loads(trace.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(failure["event"], "run_failed")
        self.assertEqual(failure["endpoint"], "/v1/systemone")
        self.assertEqual(failure["error_type"], "TimeoutError")
        self.assertGreaterEqual(failure["duration_ms"], 0)
        self.assertNotIn("sensitive error detail", json.dumps(failure))
        history = MessageSessionStore(self.root, "retrieve-embedding").paths("decision-down").history
        self.assertFalse(history.exists())

    def test_decision_failure_falls_back_to_agent_without_filter_and_recovers(self) -> None:
        config = RuntimeConfig(
            role="retrieve",
            memory_root=self.root,
            retrieve_backend="embedding",
            embedding=self.embedding_config,
            retrieve_decision=self.decision_config,
            retrieve_filter=AgentCliConfig("codex", "gpt-6-luna", "low"),
            runtime_mode="cli-agent",
            agent_cli=AgentCliConfig("codex", "test-model", "high"),
        )
        codex_filter = Mock(run=Mock(return_value="filtered text"))
        with patch("rightmemory.retrieval_filter.RetrievalFilter", return_value=codex_filter), \
                patch.object(RightMemoryRuntime, "_build_cli_agent", return_value=Mock()), \
                patch.object(RightMemoryRuntime, "_pull_file_views_for_retrieve"), \
                patch.object(RightMemoryRuntime, "_finish_retrieve_sync"), \
                patch.object(RightMemoryRuntime, "_run_session_cli_agent", return_value="agent fallback") as fallback:
            runtime = RightMemoryRuntime(config, codex_runner=Mock())
            self.addCleanup(runtime.cleanup)
            runtime._embedding_retriever.client = FakeEmbeddingClient()
            decision_client = Mock()
            decision_client.score_helpful.side_effect = DecisionServiceError("offline")
            runtime._embedding_retriever.decision.client = decision_client
            with self.assertLogs("rightmemory.runtime", level="WARNING"):
                output = runtime.run_session_turn("fb", "Find context")
            self.assertEqual(output, "agent fallback")
            fallback.assert_called_once_with("fb", "Find context", include_returned=False)
            codex_filter.run.assert_not_called()

            decision_client.score_helpful.side_effect = None
            decision_client.score_helpful.return_value = 0.8
            recovered = runtime.run_session_turn("recovered", "Find context")
            self.assertEqual(recovered, "filtered text")
            codex_filter.run.assert_called_once()

    def test_runtime_rejects_decision_config_on_agent_backend(self) -> None:
        config = RuntimeConfig(
            role="retrieve",
            memory_root=self.root,
            retrieve_backend="agent",
            retrieve_decision=self.decision_config,
            model_id="test:model",
        )
        with self.assertRaises(ValueError):
            RightMemoryRuntime(config)


if __name__ == "__main__":
    unittest.main()
