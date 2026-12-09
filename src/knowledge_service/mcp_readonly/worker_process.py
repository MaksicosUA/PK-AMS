"""Start worker subprocesses off the protocol loop and attach bounded async pipes."""

import asyncio
from contextlib import suppress
from functools import partial
import subprocess


class WorkerProcess:
    def __init__(self, child: subprocess.Popen[bytes]) -> None:
        self._child = child
        self._input: asyncio.WriteTransport | None = None
        self._output: asyncio.ReadTransport | None = None
        self._diagnostics: asyncio.ReadTransport | None = None
        self._exit: asyncio.Future[int] | None = None

    async def connect(self, limit: int) -> None:
        loop = asyncio.get_running_loop()
        # The base protocol discards every chunk without storing or logging it.
        # A pipe also works after Landlock has denied opening /dev/null for write.
        self._diagnostics, _ = await loop.connect_read_pipe(asyncio.Protocol, self._child.stderr)
        self.stdout = asyncio.StreamReader(limit=limit)
        self._output, _ = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(self.stdout), self._child.stdout,
        )
        self._input, protocol = await loop.connect_write_pipe(
            asyncio.streams.FlowControlMixin, self._child.stdin,
        )
        self.stdin = asyncio.StreamWriter(self._input, protocol, None, loop)

    @property
    def returncode(self) -> int | None:
        return self._child.returncode

    def kill(self) -> None:
        self._child.kill()

    async def wait(self) -> int:
        if self._exit is None:
            self._exit = asyncio.get_running_loop().run_in_executor(None, self._child.wait)
        return await asyncio.shield(self._exit)

    async def communicate(self) -> None:
        # The bounded stdout reader owns results. Stderr was drained without buffering.
        if self._input is not None:
            if not self._input.is_closing():
                self._input.abort()
        else:
            self._child.stdin.close()
        if self._output is not None:
            self._output.close()
        else:
            self._child.stdout.close()
        if self._diagnostics is not None:
            self._diagnostics.close()
        else:
            self._child.stderr.close()
        try:
            await self.wait()
        except asyncio.CancelledError:
            await self.wait()
            raise


async def create_subprocess_exec(
    *argv: str, stdin: int, stdout: int, stderr: int, limit: int,
) -> WorkerProcess:
    # The session supervisor admits only one launch, including cleanup. The
    # executor thread starts after Landlock and passes its restrictions to the child.
    loop = asyncio.get_running_loop()
    start = partial(subprocess.Popen, argv, stdin=stdin, stdout=stdout, stderr=stderr, bufsize=0)
    pending = loop.run_in_executor(None, start)
    try:
        child = await asyncio.shield(pending)
    except asyncio.CancelledError:
        # Popen cannot be cancelled. If it produces a child, keep ownership and
        # reap it before reporting cancellation. No request has reached its stdin.
        with suppress(OSError):
            late = WorkerProcess(await asyncio.shield(pending))
            late.kill()
            await late.communicate()
        raise

    process = WorkerProcess(child)
    try:
        await process.connect(limit)
    except BaseException:
        process.kill()
        await process.communicate()
        raise
    return process
