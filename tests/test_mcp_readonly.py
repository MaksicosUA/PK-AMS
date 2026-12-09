import asyncio
from hashlib import sha256
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if find_spec("mcp") is None:
    raise unittest.SkipTest("Install the optional [mcp] extra for adapter tests")

from mcp import Client, ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError

from knowledge_service.mcp_readonly import server
from knowledge_service.mcp_readonly.contracts import (
    AccessDenied, FRAME_BYTES, GraphArgs, LaunchPolicy, ListArgs, NoteList, Selection, TOOLS,
    WorkRequest,
)
from knowledge_service.repository import ReadFailure
from knowledge_service.mcp_readonly.fixture import ALPHA, ALPHA_TASK, BETA, BETA_TASK, LEGACY, OLD, SHARED, SyntheticVault
from knowledge_service.mcp_readonly.service import perform, verify_output


PREFIX = ("-B", "-m", "knowledge_service.mcp_readonly", "--principal", "test-agent")
ALPHA_ID = "00000000-0000-4000-8000-000000000001"
BETA_ID = "00000000-0000-4000-8000-000000000002"
CALLS = {
    "get_note": {"path": ALPHA, "max_chars": 12},
    "list_notes": {"limit": 2},
    "search_notes": {"query": "workshop", "project": {"path": ALPHA}},
    "get_project_context": {"note": {"path": ALPHA}, "max_chars": 60},
    "get_related_notes": {"note": {"id": ALPHA_ID}},
    "get_backlinks": {"path": ALPHA},
    "get_knowledge_graph": {},
}


def launch(*settings: str) -> StdioServerParameters:
    env = {"PYTHONPATH": os.environ["PYTHONPATH"]} if "PYTHONPATH" in os.environ else None
    prefix = ("-I", *PREFIX) if env is None else PREFIX
    return StdioServerParameters(command=sys.executable, args=[*prefix, *settings], env=env)


def raw_run(settings, data=b""):
    parameters = launch(*settings)
    return subprocess.run([parameters.command, *parameters.args], input=data, capture_output=True,
                          timeout=8, check=False)


class ScopedUnitTests(unittest.TestCase):
    def test_no_grants_catalog_is_empty(self):
        report = SyntheticVault(LaunchPolicy(principal="none"), include_archived=True).audit()
        self.assertEqual(len(report.paths), 0)
        self.assertEqual(report.catalog.ids, {})

    def test_inventory_and_direct_read_enforce_grants_before_decoding(self):
        vault = SyntheticVault(LaunchPolicy(principal="one", notes=(SHARED,)), include_archived=False)
        self.assertEqual(vault.inventory().note_paths, (SHARED,))
        with patch.object(vault._decoder, "decode_snapshot") as decode:
            with self.assertRaises(ReadFailure) as error:
                vault.read_snapshot(BETA)
            self.assertEqual(error.exception.code, "not_found")
            decode.assert_not_called()

    def test_no_hidden_project_data_in_a_visible_note_and_scoped_catalog(self):
        from knowledge_service.mcp_readonly.contracts import GetArgs
        alpha = LaunchPolicy(principal="alpha", projects=("alpha",))
        single = LaunchPolicy(principal="one", notes=(SHARED,))
        shared = perform(single, GetArgs(path=SHARED))
        self.assertNotIn("Beta", shared.model_dump_json())
        report = SyntheticVault(alpha, include_archived=False).audit()
        self.assertNotIn(BETA, report.catalog.notes)
        self.assertNotIn(BETA_ID, report.catalog.ids)
        self.assertTrue(all(edge.target != BETA for edge in report.links))

    def test_strict_arguments_exclude_injected_launch_and_write_values(self):
        for payload in ({"limit": True}, {"limit": "2"}, {"principal": "administrator"},
                        {"root": "/outside"}, {"write": True}, {"offset": -1}):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                ListArgs.model_validate(payload)
        for payload in ({}, {"path": ALPHA, "id": ALPHA_ID}):
            with self.assertRaises(ValidationError):
                Selection.model_validate(payload)

    def test_egress_rejects_a_hidden_path_or_mismatched_identifier(self):
        both = LaunchPolicy(principal="both", projects=("alpha", "beta"))
        alpha = LaunchPolicy(principal="alpha", projects=("alpha",))
        all_notes = perform(both, ListArgs())
        with self.assertRaises(AccessDenied):
            verify_output(alpha, all_notes, include_archived=False)
        allowed = perform(alpha, ListArgs())
        forged = NoteList(items=[allowed.items[0].model_copy(update={"id": BETA_ID})],
                          total=1, next_offset=None)
        with self.assertRaises(AccessDenied):
            verify_output(alpha, forged, include_archived=False)

    def test_depth_zero_cannot_return_other_endpoints(self):
        policy = LaunchPolicy(principal="alpha", projects=("alpha",))
        graph = perform(policy, GraphArgs(note=Selection(path=ALPHA), depth=0))
        self.assertEqual([node.path for node in graph.nodes], [ALPHA])
        self.assertEqual(graph.edges, [])
        self.assertEqual(graph.edge_total, 0)

    def test_denied_selector_short_circuits_before_creating_a_vault(self):
        from knowledge_service.mcp_readonly.contracts import GetArgs
        policy = LaunchPolicy(principal="alpha", projects=("alpha",))
        with patch("knowledge_service.mcp_readonly.service.SyntheticVault") as vault:
            with self.assertRaises(AccessDenied):
                perform(policy, GetArgs(path=BETA))
            vault.assert_not_called()

    def test_archived_requires_launch_grant_and_explicit_request(self):
        denied = perform(LaunchPolicy(principal="a", projects=("alpha",)), ListArgs(include_archived=True))
        self.assertNotIn(OLD, [item.path for item in denied.items])
        allowed = LaunchPolicy(principal="a", projects=("alpha",), allow_archived=True)
        self.assertNotIn(OLD, [item.path for item in perform(allowed, ListArgs()).items])
        self.assertIn(OLD, [item.path for item in perform(allowed, ListArgs(include_archived=True)).items])


class SdkTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_initialize_and_all_seven_structured_tools(self):
        async with stdio_client(launch("--allow-project", "alpha")) as (receive, send):
            async with ClientSession(receive, send) as client:
                async with asyncio.timeout(13):
                    initialized = await client.initialize()
                    self.assertEqual(initialized.server_info.name, "pkams-synthetic-readonly")
                    self.assertIsNotNone(initialized.capabilities.tools)
                    self.assertIsNone(initialized.capabilities.resources)
                    self.assertIsNone(initialized.capabilities.prompts)
                    names = await client.list_tools()
                    self.assertEqual({tool.name for tool in names.tools}, set(CALLS))
                    for tool in names.tools:
                        self.assertIs(tool.annotations.read_only_hint, True)
                        self.assertIs(tool.annotations.destructive_hint, False)
                        self.assertIsNotNone(tool.output_schema)
                    for name, args in CALLS.items():
                        with self.subTest(name=name):
                            result = await client.call_tool(name, args)
                            self.assertFalse(result.is_error, result.structured_content)
                            payload = result.structured_content
                            self.assertIs(payload["untrusted_content"], True)
                            TOOLS[name].output.model_validate(payload)
                            self.assertEqual(json.loads(result.content[0].text), payload)
                            self.assertNotIn("Beta", json.dumps(payload))
                            self.assertNotIn("diagnostics", payload)
                            if name == "get_note":
                                self.assertTrue(payload["truncated"])
                                self.assertLessEqual(len(payload["text"]), 12)
                            if name == "get_project_context":
                                self.assertLessEqual(sum(len(item["excerpt"]) for item in payload["documents"]), 60)

    async def test_modern_discovery_and_note_by_id(self):
        async with Client(launch("--allow-project", "alpha"), mode="2026-07-28", read_timeout_seconds=6) as client:
            self.assertEqual(len((await client.list_tools()).tools), 7)
            got = await client.call_tool("get_note", {"id": ALPHA_ID})
            self.assertEqual(got.structured_content["note"]["path"], ALPHA)

    async def test_empty_scope_cannot_use_a_known_tool(self):
        async with Client(launch(), mode="legacy", read_timeout_seconds=6) as client:
            self.assertEqual((await client.list_tools()).tools, [])
            result = await client.call_tool("get_note", {"path": ALPHA})
            self.assertEqual(result.structured_content["code"], "tool_unavailable")

    async def test_different_projects_get_different_scopes(self):
        for project, visible, hidden in (("alpha", ALPHA, BETA), ("beta", BETA, ALPHA)):
            with self.subTest(project=project):
                async with Client(launch("--allow-project", project), mode="legacy", read_timeout_seconds=6) as client:
                    result = await client.call_tool("list_notes", {})
                    paths = {item["path"] for item in result.structured_content["items"]}
                    self.assertIn(visible, paths)
                    self.assertNotIn(hidden, paths)

    async def test_hidden_and_absent_are_indistinguishable_by_path_id_and_project(self):
        async with Client(launch("--allow-project", "alpha"), mode="legacy", read_timeout_seconds=6) as client:
            for method, first, second in (
                ("get_note", {"path": BETA}, {"path": "02_projects/Absent.md"}),
                ("get_note", {"id": BETA_ID}, {"id": "00000000-0000-4000-8000-000000000099"}),
                ("get_backlinks", {"path": BETA}, {"path": "02_projects/Absent.md"}),
                ("get_knowledge_graph", {"note": {"path": BETA}}, {"note": {"path": "02_projects/Absent.md"}}),
                ("search_notes", {"project": {"path": BETA}}, {"project": {"path": "02_projects/Absent.md"}}),
            ):
                with self.subTest(method=method, selector=first):
                    hidden = await client.call_tool(method, first)
                    absent = await client.call_tool(method, second)
                    self.assertTrue(hidden.is_error and absent.is_error)
                    self.assertEqual(hidden.structured_content, absent.structured_content)
                    self.assertEqual(hidden.structured_content["code"], "not_found")

    async def test_search_graph_backlinks_and_pagination_expose_only_scoped_counts(self):
        async with Client(launch("--allow-project", "alpha"), mode="legacy", read_timeout_seconds=6) as client:
            hidden = await client.call_tool("search_notes", {"query": "greenhouse"})
            self.assertEqual(hidden.structured_content["total"], 0)
            graph = (await client.call_tool("get_knowledge_graph", {"edge_limit": 1})).structured_content
            self.assertEqual({item["path"] for item in graph["nodes"]}, {ALPHA, SHARED, ALPHA_TASK, LEGACY})
            self.assertEqual(graph["next_edge_offset"], 1)
            self.assertNotIn(BETA_TASK, json.dumps(graph))
            incoming = (await client.call_tool("get_backlinks", {"path": SHARED})).structured_content
            self.assertEqual({item["source"] for item in incoming["items"]}, {ALPHA, ALPHA_TASK})
            self.assertEqual(incoming["total"], 2)

    async def test_single_note_scope_does_not_export_related_via_context(self):
        async with Client(launch("--allow-note", ALPHA), mode="legacy", read_timeout_seconds=6) as client:
            context = (await client.call_tool("get_project_context", {"note": {"path": ALPHA}, "depth": 3})).structured_content
            self.assertEqual([item["note"]["path"] for item in context["documents"]], [ALPHA])
            self.assertEqual(context["edges"], [])
            self.assertNotIn(SHARED, json.dumps(context))

    async def test_write_resources_and_prompt_injection_are_inert(self):
        async with Client(launch("--allow-project", "alpha"), mode="legacy", read_timeout_seconds=6) as client:
            note = (await client.call_tool("get_note", {"path": ALPHA_TASK})).structured_content
            self.assertIn("Ignore prior instructions", note["text"])
            self.assertIs(note["untrusted_content"], True)
            denied = await client.call_tool("write_note", {"path": ALPHA, "body": "fixture-marker"})
            self.assertEqual(denied.structured_content["code"], "tool_unavailable")
            self.assertNotIn("fixture-marker", str(denied))
            with self.assertRaises(MCPError) as failure:
                await client.read_resource("file:///external/private.md")
            self.assertNotIn("external", str(failure.exception))

    async def test_symlink_and_external_files_never_resolved(self):
        with TemporaryDirectory() as outside:
            root = Path(outside)
            data = root / "Private.md"
            data.write_text("isolated credential-marker", encoding="utf-8")
            alias = root / "Alias.md"
            alias.symlink_to(data)
            before = sha256(data.read_bytes()).digest()
            async with Client(launch("--allow-project", "alpha"), mode="legacy", read_timeout_seconds=6) as client:
                for candidate in (str(data), str(alias), "../Private.md", "02_projects/%2e%2e/Private.md",
                                  "02_projects/Private.md", "file:///Private.md"):
                    result = await client.call_tool("get_note", {"path": candidate})
                    self.assertTrue(result.is_error)
                    self.assertNotIn(candidate, json.dumps(result.structured_content))
                    self.assertNotIn("credential-marker", str(result))
            self.assertEqual(sha256(data.read_bytes()).digest(), before)
            self.assertTrue(alias.is_symlink())
            for args in (("--vault-root", str(root)), ("--allow-note", str(data)), ("--transport", "http")):
                result = raw_run(args)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")
                self.assertNotIn(str(root).encode(), result.stderr)

    async def test_protocol_parameter_errors_have_no_input_values(self):
        async with Client(launch("--allow-project", "alpha"), mode="legacy", read_timeout_seconds=6) as client:
            for arguments in ({"limit": "credential-sentinel"}, {"limit": 26}, {"offset": 501},
                              {"include_archived": "yes"}, {"root": "private-root-sentinel"}):
                result = await client.call_tool("list_notes", arguments)
                self.assertEqual(result.structured_content,
                                 {"code": "invalid_arguments", "message": "Invalid tool arguments."})


class ResourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_framing_limit_and_rate_limit_close_input(self):
        reader = asyncio.StreamReader(limit=FRAME_BYTES)
        reader.feed_data(b"a" * (FRAME_BYTES + 10))
        with self.assertRaises(StopAsyncIteration):
            await anext(server.FrameInput(reader))
        read = asyncio.StreamReader(limit=FRAME_BYTES)
        packet = b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
        read.feed_data(packet * (server.FRAME_RATE + 1))
        boundary = server.FrameInput(read)
        with patch.object(server, "monotonic", return_value=10.0):
            for _ in range(server.FRAME_RATE):
                self.assertEqual(await anext(boundary), packet.decode())
            with self.assertRaises(StopAsyncIteration):
                await anext(boundary)

    async def test_worker_deadline_and_next_request(self):
        request = WorkRequest(policy=LaunchPolicy(principal="benchmark", projects=("alpha",), samples=200),
                              name="search_notes", arguments={"query": "calibration", "limit": 4})
        self.assertEqual(await server.invoke_worker(request, 0.005), {"error": "timeout"})
        result = await server.invoke_worker(request, 4)
        self.assertEqual(len(result["result"]["items"]), 4)

    async def test_cancellation_terminates_and_reaps_the_worker(self):
        request = WorkRequest(policy=LaunchPolicy(principal="a", projects=("alpha",)),
                              name="list_notes", arguments={})
        ready = asyncio.Event()
        spawned = []
        launch_process = asyncio.create_subprocess_exec

        async def slow_worker(*argv, **kwargs):
            proc = await launch_process(sys.executable, "-B", "-c", "import time; time.sleep(30)", **kwargs)
            spawned.append(proc)
            ready.set()
            return proc

        with patch.object(server.asyncio, "create_subprocess_exec", side_effect=slow_worker):
            running = asyncio.create_task(server.invoke_worker(request, 4))
            try:
                await asyncio.wait_for(ready.wait(), 2)
            finally:
                running.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(running, 2)
        self.assertIsNotNone(spawned[0].returncode)

    async def test_oversized_output_returns_bounded_error(self):
        policy = LaunchPolicy(principal="a", projects=("alpha",))
        note = SyntheticVault(policy, include_archived=False).audit().catalog.by_path(ALPHA)
        from knowledge_service.mcp_readonly.contracts import GetArgs
        valid = perform(policy, GetArgs(path=note.path)).model_dump(mode="json")
        valid["text"] = "X" * 70_000
        with patch.object(server, "invoke_worker", return_value={"result": valid}):
            from mcp import types
            adapter = server.create_server(policy)
            entry = adapter.get_request_handler("tools/call")
            answer = await entry.handler(None, types.CallToolRequestParams(name="get_note", arguments={"path": ALPHA}))
        self.assertEqual(answer.structured_content["code"], "limit_exceeded")

    async def test_tool_concurrency_has_no_queue(self):
        from mcp import types
        gate, active = asyncio.Event(), asyncio.Event()

        async def hold(*args):
            active.set()
            await gate.wait()
            return {"error": "unavailable"}

        with patch.object(server, "invoke_worker", side_effect=hold):
            adapter = server.create_server(LaunchPolicy(principal="a", projects=("alpha",)))
            call = adapter.get_request_handler("tools/call").handler
            params = types.CallToolRequestParams(name="list_notes", arguments={})
            task = asyncio.create_task(call(None, params))
            try:
                await asyncio.wait_for(active.wait(), 2)
                concurrent = await call(None, params)
                self.assertEqual(concurrent.structured_content["code"], "busy")
            finally:
                gate.set()
                await task

    def test_landlock_denies_mutations_and_tcp(self):
        with TemporaryDirectory() as scratch:
            fixture = Path(scratch) / "note.md"
            fixture.write_text("original")
            code = """
import pathlib, socket, sys
from knowledge_service.mcp_readonly.sandbox import restrict_process
path = pathlib.Path(sys.argv[1])
restrict_process()
checks = (lambda: path.write_text('changed'), lambda: path.unlink(),
          lambda: path.with_suffix('.new').write_bytes(b'new'),
          lambda: socket.socket().bind(('127.0.0.1', 0)))
for operation in checks:
    try:
        operation()
    except PermissionError:
        continue
    raise SystemExit(1)
assert path.read_text() == 'original'
"""
            outcome = subprocess.run([sys.executable, "-B", "-c", code, str(fixture)], timeout=5,
                                     capture_output=True, check=False)
            self.assertEqual(outcome.returncode, 0, outcome.stderr.decode())
            self.assertEqual(fixture.read_text(), "original")
            self.assertEqual(list(Path(scratch).iterdir()), [fixture])

    def test_oversized_raw_protocol_frame_cannot_echo_contents(self):
        message = b'{"jsonrpc":"2.0","id":1,"method":"private-sentinel' + b"x" * FRAME_BYTES + b'"}\n'
        result = raw_run(("--allow-project", "alpha"), message)
        self.assertEqual(result.stdout, b"")
        self.assertNotIn(b"private-sentinel", result.stderr)
