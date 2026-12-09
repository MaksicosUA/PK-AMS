import asyncio
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

if find_spec("mcp") is None:
    raise unittest.SkipTest("Install the optional [mcp] extra for adapter tests")

from jsonschema import Draft202012Validator
from mcp import Client
from pydantic import ValidationError

from knowledge_service.mcp_readonly import server
from knowledge_service.mcp_readonly.contracts import TOOLS
from tests.test_mcp_readonly import ALPHA_ID, launch
from tests.test_mcp_stabilization import work_request


def uuid_selectors(identifier):
    selector = {"id": identifier}
    return {
        "get_note": selector,
        "get_backlinks": selector,
        "get_project_context": {"note": selector},
        "get_related_notes": {"note": selector},
        "get_knowledge_graph": {"note": selector},
        "search_notes": {"project": selector},
    }


class NativeWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_response_budget_includes_synchronous_popen_latency(self):
        started = Event()
        supervisor = server.WorkerSupervisor()

        def slow_failure(*args, **kwargs):
            started.set()
            sleep(.250)
            raise OSError("controlled launch failure")

        with patch.object(subprocess, "Popen", side_effect=slow_failure):
            try:
                began = monotonic()
                result = await server.invoke_worker(work_request(), .020, supervisor)
                elapsed = monotonic() - began
                self.assertTrue(started.is_set())
                self.assertLess(elapsed, .180)
                self.assertEqual(result, {"error": "timeout"})
                self.assertTrue(supervisor.busy)
                self.assertEqual(await server.invoke_worker(work_request(), 2, supervisor), {"error": "busy"})
            finally:
                await supervisor.close()
        self.assertFalse(supervisor.busy)

    async def test_repeated_timeouts_and_cancellation_reap_every_native_child(self):
        supervisor = server.WorkerSupervisor()
        loop = asyncio.get_running_loop()
        real_popen = subprocess.Popen
        baseline_fds = len(list(Path("/proc/self/fd").iterdir()))
        children = []

        for cancel in (False, False, False, False, True):
            with self.subTest(cancel=cancel):
                started, release = asyncio.Event(), Event()

                def late_child(*args, **kwargs):
                    loop.call_soon_threadsafe(started.set)
                    if not release.wait(3):
                        raise OSError("test did not release startup")
                    child = real_popen([sys.executable, "-B", "-c", "import time; time.sleep(30)"], **kwargs)
                    children.append(child)
                    return child

                with patch.object(subprocess, "Popen", side_effect=late_child) as spawn:
                    request = asyncio.create_task(server.invoke_worker(work_request(), 2 if cancel else .04, supervisor))
                    try:
                        await asyncio.wait_for(started.wait(), 2)
                        if cancel:
                            request.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await asyncio.wait_for(request, .15)
                        else:
                            self.assertEqual(await asyncio.wait_for(request, .18), {"error": "timeout"})
                        self.assertTrue(supervisor.busy)
                        self.assertEqual(await server.invoke_worker(work_request(), 1, supervisor), {"error": "busy"})
                        spawn.assert_called_once()
                        release.set()
                        async with asyncio.timeout(3):
                            while supervisor.busy:
                                await asyncio.sleep(.005)
                        child = children[-1]
                        self.assertEqual(child.returncode, -9)
                        with self.assertRaises(ChildProcessError):
                            os.waitpid(child.pid, os.WNOHANG)
                        self.assertTrue(all(pipe.closed for pipe in (child.stdin, child.stdout, child.stderr)))
                        self.assertEqual(len(list(Path("/proc/self/fd").iterdir())), baseline_fds)
                    finally:
                        release.set()
                        if not request.done():
                            request.cancel()
                        await asyncio.gather(request, return_exceptions=True)
                        await supervisor.close()
                        for child in children:
                            if child.returncode is None:
                                child.kill()
                                await asyncio.to_thread(child.wait)

        self.assertEqual(len(children), 5)
        result = await server.invoke_worker(work_request(), 4, supervisor)
        self.assertIn("result", result)

    async def test_executor_worker_inherits_the_landlock_write_boundary(self):
        probe = """
from pathlib import Path
import sys
sys.stdin.buffer.read()
try:
    Path(sys.argv[1]).write_text("mutation")
except PermissionError:
    print('{"error":"unavailable"}')
else:
    raise AssertionError("Landlock write boundary was not inherited")
"""
        script = """
import asyncio
import subprocess
import sys
from knowledge_service.mcp_readonly import server
from knowledge_service.mcp_readonly.contracts import LaunchPolicy, WorkRequest
from knowledge_service.mcp_readonly.sandbox import restrict_process

real_popen = subprocess.Popen
def probe_launch(*args, **kwargs):
    return real_popen([sys.executable, "-B", "-c", sys.argv[1], sys.argv[2]], **kwargs)

subprocess.Popen = probe_launch
request = WorkRequest(policy=LaunchPolicy(principal="landlock-test", projects=("alpha",)),
                      name="list_notes", arguments={})
restrict_process()
assert asyncio.run(server.invoke_worker(request, 4)) == {"error": "unavailable"}
"""
        flags = ["-I", "-B"] if "PYTHONPATH" not in os.environ else ["-B"]
        with TemporaryDirectory() as scratch:
            sample = Path(scratch) / "fixture.md"
            sample.write_text("synthetic")
            proc = await asyncio.create_subprocess_exec(
                sys.executable, *flags, "-c", script, probe, str(sample), stdout=-1, stderr=-1,
            )
            try:
                _, stderr = await asyncio.wait_for(proc.communicate(), 6)
                self.assertEqual(proc.returncode, 0, stderr.decode())
                self.assertEqual(sample.read_text(), "synthetic")
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()

    async def test_stdio_eof_reaps_a_child_returned_after_shutdown_grace(self):
        code = """
from pathlib import Path
import subprocess
import sys
import time
from knowledge_service.mcp_readonly import server

real_popen = subprocess.Popen
def late_child(*args, **kwargs):
    assert 'NoNewPrivs:\t1' in Path('/proc/thread-self/status').read_text()
    print('launch entered', file=sys.stderr, flush=True)
    time.sleep(.650)
    child = real_popen(*args, **kwargs)
    print(child.pid, file=sys.stderr, flush=True)
    return child

subprocess.Popen = late_child
server.TOOL_SECONDS = .020
raise SystemExit(server.main(['--principal', 'shutdown-test', '--allow-project', 'alpha']))
"""
        flags = ["-I", "-B"] if "PYTHONPATH" not in os.environ else ["-B"]
        proc = await asyncio.create_subprocess_exec(sys.executable, *flags, "-c", code,
                                                   stdin=-1, stdout=-1, stderr=-1)

        async def send(message):
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
            await proc.stdin.drain()

        try:
            async with asyncio.timeout(5):
                await send({"id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "shutdown-test", "version": "1"},
                }})
                self.assertIn("result", json.loads(await proc.stdout.readline()))
                self.assertIn(b"synthetic read-only", await proc.stderr.readline())
                await send({"method": "notifications/initialized"})
                await send({"id": 2, "method": "tools/call",
                            "params": {"name": "get_note", "arguments": {"id": ALPHA_ID}}})
                self.assertEqual(await proc.stderr.readline(), b"launch entered\n")
                pending = json.loads(await proc.stdout.readline())
                self.assertEqual(pending["result"]["structuredContent"]["code"], "timeout")
                await send({"id": 3, "method": "ping"})
                self.assertEqual(json.loads(await proc.stdout.readline())["id"], 3)
                proc.stdin.close()
                child_pid = int(await proc.stderr.readline())
                self.assertEqual(await proc.wait(), 0)
                self.assertFalse(Path(f"/proc/{child_pid}").exists())
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


class UuidSchemaTests(unittest.IsolatedAsyncioTestCase):
    async def test_six_advertised_uuid_schemas_match_runtime_and_sdk_calls(self):
        invalid = (
            ALPHA_ID + "\n", ALPHA_ID + "\r\n", ALPHA_ID + " ", " " + ALPHA_ID, ALPHA_ID + "\t",
            ALPHA_ID + "\u2028", ALPHA_ID[:-1] + "\0", ALPHA_ID[:-1] + "A",
            ALPHA_ID[:-1] + "１", ALPHA_ID.replace("-4000-", "-5000-"),
        )
        async with Client(launch("--allow-project", "alpha"), mode="legacy", read_timeout_seconds=6) as client:
            tools = (await client.list_tools()).tools
            self.assertEqual({tool.name for tool in tools}, set(TOOLS))
            validators = {}
            for tool in tools:
                Draft202012Validator.check_schema(tool.input_schema)
                validators[tool.name] = Draft202012Validator(tool.input_schema)
            for name, arguments in uuid_selectors(ALPHA_ID).items():
                with self.subTest(tool=name, valid=True):
                    self.assertTrue(validators[name].is_valid(arguments))
                    TOOLS[name].input.model_validate(arguments)
                    response = await client.call_tool(name, arguments)
                    self.assertFalse(response.is_error)
            for value in invalid:
                for name, arguments in uuid_selectors(value).items():
                    with self.subTest(tool=name, value=value):
                        self.assertFalse(validators[name].is_valid(arguments))
                        with self.assertRaises(ValidationError):
                            TOOLS[name].input.model_validate(arguments)
                        if value in invalid[:3]:
                            response = await client.call_tool(name, arguments)
                            self.assertTrue(response.is_error)
                            self.assertEqual(response.structured_content["code"], "invalid_arguments")
