import asyncio
from importlib.util import find_spec
import json
import sys
import unittest
from unittest.mock import patch

if find_spec("mcp") is None:
    raise unittest.SkipTest("Install the optional [mcp] extra for adapter tests")

from jsonschema import Draft202012Validator
from mcp import types
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import ValidationError

from knowledge_service.mcp_readonly import server
from knowledge_service.mcp_readonly.contracts import LaunchPolicy, TOOLS, WorkRequest
from tests.test_mcp_readonly import ALPHA, ALPHA_ID, CALLS, launch


def work_request() -> WorkRequest:
    return WorkRequest(policy=LaunchPolicy(principal="stabilization", projects=("alpha",)),
                       name="list_notes", arguments={})


class ProtocolStabilizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_unsupported_protocol_is_typed_and_allows_retry(self):
        settings = launch("--allow-project", "alpha")
        proc = await asyncio.create_subprocess_exec(
            settings.command, *settings.args, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            async def discover(version, request_id):
                request = {"jsonrpc": "2.0", "id": request_id, "method": "server/discover",
                           "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": version,
                                               "io.modelcontextprotocol/clientCapabilities": {}}}}
                proc.stdin.write((json.dumps(request) + "\n").encode())
                await proc.stdin.drain()
                return json.loads(await asyncio.wait_for(proc.stdout.readline(), 6))

            requested = "2026-01-01"
            wire = await discover(requested, 1)
            self.assertEqual(wire["error"]["code"], types.UNSUPPORTED_PROTOCOL_VERSION)
            self.assertEqual(wire["error"]["data"],
                             {"supported": list(MODERN_PROTOCOL_VERSIONS), "requested": requested})
            retry = await discover(wire["error"]["data"]["supported"][0], 2)
            self.assertEqual(retry["id"], 2)
            self.assertIn(wire["error"]["data"]["supported"][0], retry["result"]["supportedVersions"])
        finally:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except TimeoutError:
                proc.kill()
                await proc.wait()


    async def test_version_error_never_reflects_invalid_labels_or_internal_data(self):
        settings = launch("--allow-project", "alpha")
        proc = await asyncio.create_subprocess_exec(
            settings.command, *settings.args, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            request = {"jsonrpc": "2.0", "id": 1, "method": "server/discover",
                       "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": "invalid-version-marker",
                                           "io.modelcontextprotocol/clientCapabilities": {}}}}
            proc.stdin.write((json.dumps(request) + "\n").encode())
            await proc.stdin.drain()
            line = await asyncio.wait_for(proc.stdout.readline(), 6)
            self.assertEqual(json.loads(line)["error"],
                             {"code": types.INVALID_PARAMS, "message": "Request could not be completed."})
            self.assertNotIn(b"invalid-version-marker", line)
        finally:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except TimeoutError:
                proc.kill()
                await proc.wait()


class DeadlineStabilizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_reply_deadline_does_not_wait_for_unresolved_spawn(self):
        ready, release = asyncio.Event(), asyncio.Event()

        async def delayed_spawn(*args, **kwargs):
            ready.set()
            await release.wait()
            raise OSError("controlled launch failure")

        with patch.object(server.asyncio, "create_subprocess_exec", side_effect=delayed_spawn):
            request = asyncio.create_task(server.invoke_worker(work_request(), .03))
            try:
                await asyncio.wait_for(ready.wait(), 2)
                done, _ = await asyncio.wait({request}, timeout=.15)
                self.assertIn(request, done)
                self.assertEqual(request.result(), {"error": "timeout"})
            finally:
                release.set()
                await request


    async def _late_handle(self, *, cancel: bool) -> None:
        ready, release = asyncio.Event(), asyncio.Event()
        children = []
        spawn = asyncio.create_subprocess_exec
        supervisor = server.WorkerSupervisor()

        async def delayed_spawn(*args, **kwargs):
            ready.set()
            await release.wait()
            proc = await spawn(sys.executable, "-B", "-c", "import time; time.sleep(30)", **kwargs)
            children.append(proc)
            return proc

        with patch.object(server.asyncio, "create_subprocess_exec", side_effect=delayed_spawn):
            request = asyncio.create_task(server.invoke_worker(work_request(), 2 if cancel else .03, supervisor))
            try:
                await asyncio.wait_for(ready.wait(), 2)
                if cancel:
                    request.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(asyncio.shield(request), .15)
                else:
                    self.assertEqual(await asyncio.wait_for(asyncio.shield(request), .15), {"error": "timeout"})
                self.assertTrue(supervisor.busy)
                self.assertEqual(await server.invoke_worker(work_request(), 1, supervisor), {"error": "busy"})
                self.assertEqual(children, [])
                release.set()

                async with asyncio.timeout(2):
                    while supervisor.busy:
                        await asyncio.sleep(.01)
                self.assertEqual(len(children), 1)
                self.assertIsNotNone(children[0].returncode)
            finally:
                release.set()
                if not request.done():
                    request.cancel()
                await asyncio.gather(request, return_exceptions=True)
                await supervisor.close()
                for proc in children:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()

    async def test_timeout_reaps_late_handle_before_reopening_worker_slot(self):
        await self._late_handle(cancel=False)

    async def test_cancellation_during_spawn_reaps_late_handle(self):
        await self._late_handle(cancel=True)

    async def test_shutdown_cancels_a_spawn_that_has_not_returned(self):
        supervisor = server.WorkerSupervisor()
        ready, finalized = asyncio.Event(), asyncio.Event()

        async def delayed_spawn(*args, **kwargs):
            ready.set()
            try:
                await asyncio.Future()
            finally:
                finalized.set()

        with patch.object(server.asyncio, "create_subprocess_exec", side_effect=delayed_spawn):
            request = asyncio.create_task(server.invoke_worker(work_request(), 2, supervisor))
            try:
                await asyncio.wait_for(ready.wait(), 2)
                request.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await request
                self.assertTrue(supervisor.busy)
                await asyncio.wait_for(supervisor.close(), 1)
                self.assertTrue(finalized.is_set())
                self.assertFalse(supervisor.busy)
            finally:
                if not request.done():
                    request.cancel()
                await asyncio.gather(request, return_exceptions=True)
                await supervisor.close()


class SchemaStabilizationTests(unittest.TestCase):
    def test_advertised_schemas_match_runtime_selector_shapes_for_all_tools(self):
        both = {"path": ALPHA, "id": ALPHA_ID}
        bad_selection = ({}, both, {"path": None}, {"id": None}, {"path": None, "id": None})
        cases = {
            "get_note": (*bad_selection, {"path": ALPHA, "id": None}, {"id": ALPHA_ID}),
            "get_backlinks": (*bad_selection, {"id": ALPHA_ID, "path": None}),
            "list_notes": ({"note": {"path": ALPHA}}, {"limit": True}, {"limit": 2}),
            "search_notes": (*({"project": value} for value in bad_selection),
                             {"project": None}, {"project": {"id": ALPHA_ID, "path": None}}),
            "get_project_context": ({}, *({"note": value} for value in bad_selection),
                                    {"note": None}, {"note": {"path": ALPHA}, "depth": 1}),
            "get_related_notes": ({}, *({"note": value} for value in bad_selection),
                                  {"note": None}, {"note": {"id": ALPHA_ID}}),
            "get_knowledge_graph": ({"depth": 1}, {"depth": 0, "note": None}, {"depth": None},
                                    *({"note": value} for value in bad_selection),
                                    {"note": None}, {"note": {"path": ALPHA}, "depth": 0}),
        }
        self.assertEqual(set(cases), set(TOOLS))
        for name, examples in cases.items():
            model = TOOLS[name].input
            schema = model.model_json_schema()
            Draft202012Validator.check_schema(schema)
            validator = Draft202012Validator(schema)
            for example in (*examples, CALLS[name]):
                with self.subTest(tool=name, arguments=example):
                    try:
                        model.model_validate(example)
                    except ValidationError:
                        accepted = False
                    else:
                        accepted = True
                    self.assertEqual(validator.is_valid(example), accepted)
