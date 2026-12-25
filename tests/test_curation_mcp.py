import asyncio
import unittest
from pathlib import Path

from mcp import Client
from mcp.server import MCPServer

from rightmemory.curation_mcp import register_curation_tools


class Backend:
    def __init__(self):
        self.calls = []
        self.error = None
        self.result = {"ok": True, "created": True, "selected_candidate_count": 3}

    def _record(self, *args):
        self.calls.append(args)
        if self.error:
            raise self.error
        return self.result

    def submit(self, session_id, evidence, request_id=None, *, executor="native"):
        return self._record("submit", session_id, evidence, request_id, executor)

    def withdraw(self, candidate_id):
        return self._record("withdraw", candidate_id)

    def begin(self, domain="all", *, mode="update", scope="", retry_task=None):
        return self._record("begin", domain, mode, scope, retry_task)

    def complete(self, task_id, output=""):
        return self._record("complete", task_id, output)

    def begin_child(self, task_id, domain, *, instructions="", retry=False):
        return self._record("begin_child", task_id, domain, instructions, retry)

    def complete_child(self, task_id, domain, attempt, *, output=""):
        return self._record("complete_child", task_id, domain, attempt, output)

    def status(self, task_id=None):
        return self._record("status", task_id)

    def count(self, domain, task_id=None):
        return self._record("count", domain, task_id)

    def search_past_candidates(self, task_id, need, limit, offset):
        return self._record("history", task_id, need, limit, offset)


class CurationMcpTests(unittest.TestCase):
    def _server(self):
        server = MCPServer("Curation test", log_level="WARNING")
        backend = Backend()
        register_curation_tools(server, Path("/unused-root"), backend=backend)
        return server, backend

    def test_native_registration_has_no_internal_executor_tool(self):
        async def names():
            server, _backend = self._server()
            async with Client(server, raise_exceptions=True) as client:
                return {tool.name for tool in (await client.list_tools()).tools}

        expected = {
            "rightmemory_submit", "rightmemory_begin_curation",
            "rightmemory_complete_curation", "rightmemory_curation_status",
            "rightmemory_count_curation_tokens", "rightmemory_withdraw_candidate",
            "rightmemory_search_past_candidates",
            "rightmemory_begin_curation_worker", "rightmemory_complete_curation_worker",
        }
        self.assertEqual(asyncio.run(names()), expected)

    def test_routes_control_arguments_without_rewriting_evidence(self):
        server, backend = self._server()
        cases = [
            ("rightmemory_begin_curation", {}, ("begin", "all", "update", "", None)),
            ("rightmemory_withdraw_candidate", {"candidate_id": "cid"}, ("withdraw", "cid")),
            ("rightmemory_submit", {"session_id": " s ", "evidence": "  source\n", "request_id": " r "}, ("submit", " s ", "  source\n", " r ", "native")),
            ("rightmemory_submit", {"session_id": "s", "evidence": "source"}, ("submit", "s", "source", None, "native")),
            ("rightmemory_begin_curation", {"domain": "skills", "mode": "maintain", "scope": "cases", "retry_task": "old"}, ("begin", "skills", "maintain", "cases", "old")),
            ("rightmemory_complete_curation", {"task_id": "task", "output": "Done"}, ("complete", "task", "Done")),
            ("rightmemory_complete_curation", {"task_id": "task"}, ("complete", "task", "")),
            ("rightmemory_begin_curation_worker", {"task_id": "task", "domain": "memory"}, ("begin_child", "task", "memory", "", False)),
            ("rightmemory_begin_curation_worker", {"task_id": "task", "domain": "skills", "retry": True}, ("begin_child", "task", "skills", "", True)),
            ("rightmemory_complete_curation_worker", {"task_id": "task", "domain": "guidance", "attempt": "attempt", "output": "Done"}, ("complete_child", "task", "guidance", "attempt", "Done")),
            ("rightmemory_curation_status", {"task_id": "task"}, ("status", "task")),
            ("rightmemory_curation_status", {}, ("status", None)),
            ("rightmemory_count_curation_tokens", {"domain": "memory"}, ("count", "memory", None)),
            ("rightmemory_count_curation_tokens", {"domain": "skills", "task_id": "task"}, ("count", "skills", "task")),
            ("rightmemory_search_past_candidates", {"task_id": "task", "need": "orchards"}, ("history", "task", "orchards", 10, 0)),
        ]

        async def exercise():
            async with Client(server, raise_exceptions=True) as client:
                for name, arguments, expected in cases:
                    with self.subTest(name=name, arguments=arguments):
                        result = await client.call_tool(name, arguments)
                        self.assertFalse(result.is_error)
                        self.assertEqual(backend.calls[-1], expected)
                        self.assertEqual(result.structured_content, backend.result)
                        self.assertEqual(len(result.content), 1)

        asyncio.run(exercise())

    def test_count_preserves_structured_error(self):
        server, backend = self._server()
        backend.error = ValueError("curator task belongs to a different domain")

        async def exercise():
            async with Client(server, raise_exceptions=True) as client:
                result = await client.call_tool(
                    "rightmemory_count_curation_tokens", {"domain": "guidance", "task_id": "memory-task"},
                )
                self.assertTrue(result.is_error)
                self.assertFalse(result.structured_content["ok"])
                self.assertEqual(result.structured_content["error"]["type"], "ValueError")

        asyncio.run(exercise())

    def test_failure_preserves_structured_error(self):
        server, backend = self._server()

        async def exercise():
            async with Client(server, raise_exceptions=True) as client:
                for error in (ValueError("invalid task"), OSError("read failed"), RuntimeError("claim replaced")):
                    with self.subTest(error_type=type(error).__name__):
                        backend.error = error
                        result = await client.call_tool("rightmemory_complete_curation", {"task_id": "task"})
                        self.assertTrue(result.is_error)
                        self.assertFalse(result.structured_content["ok"])
                        self.assertEqual(result.structured_content["error"]["type"], type(error).__name__)
                        self.assertIn("message", result.structured_content["error"])
                        self.assertEqual(len(result.content), 1)

        asyncio.run(exercise())

    def test_backend_rejection_preserves_error_flag(self):
        server, backend = self._server()
        backend.result = {"ok": False, "status": "rejected"}

        async def exercise():
            async with Client(server, raise_exceptions=True) as client:
                result = await client.call_tool("rightmemory_complete_curation", {"task_id": "task"})
                self.assertTrue(result.is_error)
                self.assertEqual(result.structured_content, backend.result)
                self.assertEqual(len(result.content), 1)

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
