"""Own SIGINT before the slow imports, so that an interrupted start prints no traceback."""

# Both modules are loaded by the interpreter already. Importing `signal` would pull in
# `enum` first and leave a few milliseconds in which SIGINT still raises.
import _signal
import os


def _interrupted_during_startup(signum, frame) -> None:
    # No worker exists yet. serve() replaces this handler with the one that cleans up.
    os.write(2, b"pkams-mcp: session closed (interrupted)\n")
    os._exit(0)


_signal.signal(_signal.SIGINT, _interrupted_during_startup)

from .server import main

raise SystemExit(main())
