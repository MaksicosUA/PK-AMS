import asyncio
from contextlib import asynccontextmanager
from importlib.util import find_spec
import json
import os
from pathlib import Path
import signal
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

if find_spec("mcp") is None:
    raise unittest.SkipTest("Install the optional [mcp] extra for adapter tests")

from jsonschema import Draft202012Validator
from mcp import Client, types
from pydantic import ValidationError

from knowledge_service.mcp_readonly import server
from knowledge_service.mcp_readonly.contracts import LaunchPolicy, TOOLS
from tests.test_mcp_readonly import ALPHA, launch


def request(identifier, method, params=None):
    frame = {"jsonrpc": "2.0", "id": identifier, "method": method}
    if params is not None:
        frame["params"] = params
    return frame


def tool(identifier, name="list_notes", **arguments):
    return request(identifier, "tools/call", {"name": name, "arguments": arguments})


def code(frame):
    return frame["result"]["structuredContent"].get("code", "ok")


def children(pid):
    result = set()
    for thread in Path(f"/proc/{pid}/task").iterdir():
        try:
            result.update(int(child) for child in (thread / "children").read_text().split())
        except FileNotFoundError:
            continue
    return result


@asynccontextmanager
async def raw_stdio(*, env=None, program=None):
    settings = launch("--allow-project", "alpha")
    flags = settings.args[:settings.args.index("-m")]
    args = settings.args if program is None else [*flags, "-c", program]
    transport = await asyncio.create_subprocess_exec(
        settings.command, *args, stdin=-1, stdout=-1, stderr=-1, env=env,
    )
    stderr = asyncio.create_task(transport.stderr.read())
    try:
        async with asyncio.timeout(12):
            yield transport, stderr
    finally:
        if transport.returncode is None:
            transport.kill()
        await asyncio.wait_for(transport.wait(), 3)
        await stderr


async def send(process, *frames):
    process.stdin.write(b"".join((json.dumps(frame) + "\n").encode() for frame in frames))
    await process.stdin.drain()


async def response(process):
    return json.loads(await process.stdout.readline())


async def initialize(process):
    await send(process, request(1, "initialize", {
        "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"},
    }))
    reply = await response(process)
    if "result" not in reply:
        raise AssertionError("Test initialization failed")
    await send(process, {"jsonrpc": "2.0", "method": "notifications/initialized"})


async def close(process):
    process.stdin.close()
    return await process.wait()


LIMITED_CONNECTION = """
from knowledge_service.mcp_readonly import server
server.PENDING_LIMIT = 3
raise SystemExit(server.main(["--principal", "pending-test", "--allow-project", "alpha"]))
"""


PAUSED_START = """
import os, runpy, sys, time

class Pause:
    def find_spec(self, name, path=None, target=None):
        if name == {module!r}:
            sys.meta_path.remove(self)
            os.write(1, b"startup-paused\\n")
            time.sleep(10)

sys.meta_path.insert(0, Pause())
sys.argv = ["pkams-mcp", "--principal", "startup-test", "--allow-project", "alpha"]
runpy.run_module("knowledge_service.mcp_readonly", run_name="__main__", alter_sys=True)
"""


class QueueReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_fifo_limit_and_one_worker_over_stdio(self):
        async with raw_stdio() as (process, stderr):
            await initialize(process)
            await send(process, *(tool(i, offset=i - 2) for i in range(2, 8)))
            replies = [await response(process) for _ in range(6)]
            self.assertEqual([(reply["id"], code(reply)) for reply in replies if code(reply) != "ok"],
                             [(7, "busy")])
            self.assertEqual([reply["id"] for reply in replies if code(reply) == "ok"], [2, 3, 4, 5, 6])
            self.assertEqual(children(process.pid), set())
            self.assertEqual(await close(process), 0)
            self.assertIn(b"session closed (end of input)", await stderr)

    async def test_cancelled_and_expired_waiters_leave_capacity_for_the_next_request(self):
        gate, entered = asyncio.Event(), asyncio.Event()
        started = []

        async def hold(request, *unused):
            started.append(request.name)
            if len(started) == 1:
                entered.set()
                await gate.wait()
            return {"error": "unavailable"}

        policy = LaunchPolicy(principal="test", projects=("alpha",))
        queue = server.ToolQueue(2)
        connection = server.create_server(policy, queue=queue)
        call = connection.get_request_handler("tools/call").handler
        first_params = types.CallToolRequestParams(name="list_notes", arguments={})
        deadline_params = types.CallToolRequestParams(name="get_note", arguments={"path": ALPHA})
        with patch.object(server, "invoke_worker", side_effect=hold), patch.object(server, "TOOL_SECONDS", .04):
            first = asyncio.create_task(call(None, first_params))
            cancelled = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                cancelled = asyncio.create_task(call(None, first_params))
                await asyncio.sleep(0)
                expired = await asyncio.wait_for(call(None, deadline_params), 1)
                self.assertEqual(expired.structured_content["code"], "timeout")
                cancelled.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await cancelled
                next_request = asyncio.create_task(call(None, first_params))
                await asyncio.sleep(0)
                self.assertEqual(started, ["list_notes"])
                gate.set()
                await asyncio.wait_for(next_request, 1)
                self.assertEqual(started, ["list_notes", "list_notes"])
            finally:
                gate.set()
                if cancelled is not None and not cancelled.done():
                    cancelled.cancel()
                await first
                queue.close()

    async def test_tool_cancel_notification_removes_queued_request(self):
        async with raw_stdio(program=LIMITED_CONNECTION) as (process, _):
            await initialize(process)
            await send(
                process, tool(2), tool(3), tool(4),
                {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 3}},
            )
            replies = [await response(process) for _ in range(2)]
            self.assertEqual([(reply["id"], code(reply)) for reply in replies], [(2, "ok"), (4, "ok")])
            await send(process, request(5, "ping"))
            self.assertEqual((await response(process))["id"], 5)
            await send(process, tool(6), tool(7), tool(8))
            self.assertEqual([(await response(process))["id"] for _ in range(3)], [6, 7, 8])
            self.assertEqual(await close(process), 0)

    async def test_capacity_is_held_while_late_worker_is_reaped(self):
        program = """
import subprocess
from time import sleep
from knowledge_service.mcp_readonly import server
real_popen = subprocess.Popen
def slow_first(*args, **kwargs):
    global launches
    launches += 1
    if launches == 1:
        sleep(.650)
    return real_popen(*args, **kwargs)
launches = 0
subprocess.Popen = slow_first
server.TOOL_SECONDS = .020
raise SystemExit(server.main(["--principal", "late-test", "--allow-project", "alpha"]))
"""
        async with raw_stdio(program=program) as (process, _):
            await initialize(process)
            await send(process, tool(2, "get_note", path=ALPHA))
            self.assertEqual(code(await response(process)), "timeout")
            await send(process, *(tool(i) for i in range(3, 8)))
            rejected = await response(process)
            self.assertEqual((rejected["id"], code(rejected)), (7, "busy"))
            admitted = [await response(process) for _ in range(4)]
            self.assertEqual([(reply["id"], code(reply)) for reply in admitted],
                             [(3, "ok"), (4, "ok"), (5, "ok"), (6, "ok")])
            self.assertEqual(children(process.pid), set())
            self.assertEqual(await close(process), 0)


class TransportReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_sigint_shutdown_cleans_active_worker_and_queue(self):
        for active in (False, True):
            with self.subTest(active=active):
                async with raw_stdio() as (process, stderr):
                    await initialize(process)
                    pids = set()
                    if active:
                        await send(process, *(tool(i) for i in range(2, 7)))
                        async with asyncio.timeout(2):
                            while not (pids := children(process.pid)):
                                await asyncio.sleep(.003)
                        self.assertEqual(len(pids), 1)
                    process.send_signal(signal.SIGINT)
                    self.assertEqual(await asyncio.wait_for(process.wait(), 5), 0)
                    self.assertTrue(all(not Path(f"/proc/{pid}").exists() for pid in pids))
                    diag = (await stderr).splitlines()
                    self.assertEqual(diag, [b"pkams-mcp: synthetic read-only pilot started",
                                            b"pkams-mcp: session closed (interrupted)"])

    async def test_sigint_during_startup_prints_only_the_fixed_reason(self):
        # Pause the real entry point inside its slow imports, before serve() exists.
        for module in ("knowledge_service.mcp_readonly.server", "mcp.server.stdio"):
            with self.subTest(module=module):
                async with raw_stdio(program=PAUSED_START.format(module=module)) as (process, stderr):
                    self.assertEqual(await process.stdout.readline(), b"startup-paused\n")
                    process.send_signal(signal.SIGINT)
                    self.assertEqual(await asyncio.wait_for(process.wait(), 5), 0)
                    self.assertEqual(await process.stdout.read(), b"")
                    self.assertEqual((await stderr).splitlines(),
                                     [b"pkams-mcp: session closed (interrupted)"])

    async def test_valid_request_gets_rate_error_then_session_recovers(self):
        async with raw_stdio() as (process, stderr):
            await initialize(process)
            for i in range(2, 32):
                await send(process, request(i, "ping"))
                self.assertEqual((await response(process))["id"], i)
            await send(process, request("limited", "ping"),
                       {"jsonrpc": "2.0", "method": "notifications/ignored"})
            rejected = await response(process)
            self.assertEqual(rejected, {"jsonrpc": "2.0", "id": "limited", "error": {
                "code": server.RATE_LIMIT_ERROR, "message": "Request rate limit exceeded.",
            }})
            await asyncio.sleep(1.05)
            await send(process, request("recovered", "ping"))
            self.assertEqual((await response(process))["id"], "recovered")
            self.assertEqual(await close(process), 0)
            self.assertNotIn(b"rate limit exceeded", await stderr)

    async def test_critical_input_rate_closes_with_bounded_errors(self):
        async with raw_stdio() as (process, stderr):
            await initialize(process)
            await send(process, *(request(i, "ping") for i in range(2, 2 + 32 + 8 + 1)))
            data = await process.stdout.read()
            self.assertEqual(await process.wait(), 0)
            self.assertIn(b"session closed (input rate limit exceeded)", await stderr)
            frames = [json.loads(line) for line in data.splitlines()]
            rejected = [frame for frame in frames if frame.get("error", {}).get("code") == server.RATE_LIMIT_ERROR]
            self.assertEqual(len(rejected), 8)
            self.assertLessEqual(len(frames), 38)

    async def test_pending_request_cap_is_independent_of_the_input_rate(self):
        async with raw_stdio(program=LIMITED_CONNECTION) as (process, stderr):
            await initialize(process)
            await send(process, tool(2), tool(3), tool(4), tool(5))
            await process.stdout.read()
            self.assertEqual(await process.wait(), 0)
            self.assertIn(b"session closed (too many pending requests)", await stderr)

    async def test_rate_reply_never_reuses_the_id_of_a_pending_request(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b'{"jsonrpc":"2.0","id":"7","method":"ping"}\n')
        pending = server.PendingRequests()
        self.assertIsNone(pending.admit(7, dispatch=True))
        diag = server.SessionDiagnostics()
        output = SimpleNamespace(rate_error=AsyncMock())
        frames = server.FrameInput(reader, output, diag, pending)
        frames.arrivals.extend([10.0] * server.FRAME_RATE)
        with patch.object(server, "monotonic", return_value=10.0), self.assertRaises(StopAsyncIteration):
            await anext(frames)
        output.rate_error.assert_not_awaited()
        self.assertEqual(diag.reason, server.CloseReason.REQUEST_ID)

    async def test_malformed_oversized_and_invalid_ids_have_fixed_diagnostics(self):
        cases = (
            (b'{"synthetic-marker": /bad/path\n', b"malformed input frame"),
            (b"x" * 32_768 + b"\n", b"input frame too large"),
            ((json.dumps(request("/synthetic/" + "x" * 128, "ping")) + "\n").encode(), b"invalid request ID"),
        )
        for raw, reason in cases:
            with self.subTest(reason=reason):
                async with raw_stdio() as (process, stderr):
                    process.stdin.write(raw)
                    await process.stdin.drain()
                    self.assertEqual(await process.stdout.read(), b"")
                    self.assertEqual(await process.wait(), 0)
                    self.assertEqual((await stderr).splitlines()[-1], b"pkams-mcp: session closed (" + reason + b")")

    async def test_output_stall_uses_fixed_reason(self):
        class StalledOutput:
            def write(self, raw):
                pass

            async def drain(self):
                await asyncio.Event().wait()

        diag = server.SessionDiagnostics()
        sender = server.FrameOutput(StalledOutput(), diag)
        with patch.object(server, "IO_SECONDS", .03), self.assertRaises(TimeoutError):
            await sender.rate_error(1)
        self.assertEqual(diag.reason, server.CloseReason.OUTPUT_TIMEOUT)

    async def test_verbose_worker_finishes_and_stderr_is_discarded(self):
        # Deliberately permit Python's verbose environment in the interpreter
        # executing the worker. Test both the documented and verbose behaviors.
        program = """
import subprocess, sys
from knowledge_service.mcp_readonly import server
real_popen = subprocess.Popen
def noisy(*argv, **kwargs):
    args = argv[0]
    worker = "import os,runpy; os.write(2,b'private-worker-marker' * 16000); runpy.run_module('knowledge_service.mcp_readonly.worker',run_name='__main__')"
    return real_popen([args[0], "-B", "-c", worker], **kwargs)
subprocess.Popen = noisy
raise SystemExit(server.main(["--principal", "stderr-test", "--allow-project", "alpha"]))
"""
        env = {**os.environ, "PYTHONVERBOSE": "1"}
        # Use the unisolated startup path to cover worker PYTHONVERBOSE input.
        with patch.dict(os.environ, {"PYTHONPATH": os.environ.get("PYTHONPATH", "")}):
            async with raw_stdio(env=env, program=program) as (process, stderr):
                await initialize(process)
                await send(process, tool(2, "get_note", path=ALPHA))
                reply = await response(process)
                self.assertEqual(code(reply), "ok")
                self.assertEqual(await close(process), 0)
                diag = await stderr
                self.assertNotIn(b"private-worker-marker", diag)
                self.assertNotIn("private-worker-marker", json.dumps(reply))


class SchemaReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_advertised_constraints_and_runtime_unicode_boundaries(self):
        async with Client(launch("--allow-project", "alpha"), mode="legacy", read_timeout_seconds=6) as client:
            schema = {tool.name: Draft202012Validator(tool.input_schema) for tool in (await client.list_tools()).tools}
            cases = (
                ("get_note", {"path": "a%2e"}, False, False),
                ("get_note", {"path": "/sample/path.md"}, False, False),
                ("get_note", {"path": "a/.b"}, False, False),
                ("get_note", {"path": "a//b"}, False, False),
                ("get_note", {"path": "a/b\n"}, False, False),
                ("get_note", {"path": "a:b#c?d"}, False, False),
                ("get_note", {"path": "02_projects/Синтетика.md"}, True, True),
                ("search_notes", {"status": "bogus"}, False, False),
                ("search_notes", {"status": "active"}, True, True),
                ("search_notes", {"tags": ["a b"]}, False, False),
                ("search_notes", {"tags": ["#123"]}, False, False),
                ("search_notes", {"tags": ["#¹²"]}, True, False),
                ("search_notes", {"tags": ["#український"]}, True, True),
                ("search_notes", {"tags": ["x\u2009y"]}, False, False),
                ("search_notes", {"query": "!!!"}, False, False),
                ("search_notes", {"query": "…"}, True, False),
                ("search_notes", {"query": "word " * 65}, True, False),
                ("search_notes", {"query": "  \t"}, True, True),
                ("search_notes", {"query": "п’ятий"}, True, True),
                ("list_notes", {"limit": 2.0}, True, False),
            )
            for name, arguments, published, runtime in cases:
                with self.subTest(tool=name, arguments=arguments):
                    self.assertEqual(schema[name].is_valid(arguments), published)
                    if runtime:
                        TOOLS[name].input.model_validate(arguments)
                    else:
                        with self.assertRaises(ValidationError):
                            TOOLS[name].input.model_validate(arguments)
            checked = await client.call_tool("search_notes", {"status": "active", "tags": ["#synthetic"]})
            self.assertFalse(checked.is_error)
            for arguments in ({"status": "bogus"}, {"tags": ["a b"]}, {"query": "…"}):
                rejected = await client.call_tool("search_notes", arguments)
                self.assertEqual(rejected.structured_content["code"], "invalid_arguments")
