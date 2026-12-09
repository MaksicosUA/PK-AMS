"""Fail closed unless Linux can deny filesystem writes and TCP use."""

import ctypes
import os
import platform
import sys


def restrict_process() -> None:
    # Supported Linux architectures use the same Landlock syscall numbers.
    if sys.platform != "linux" or platform.machine() not in {"x86_64", "aarch64"}:
        raise RuntimeError("Unsupported runtime")
    libc = ctypes.CDLL(None, use_errno=True)
    create, restrict_self = 444, 446
    no_new_privs = 38
    if libc.syscall(create, None, 0, 1) < 4:
        raise RuntimeError("Landlock ABI 4 is required")
    # WRITE_FILE, REMOVE_*, MAKE_*, REFER and TRUNCATE. Read/execute are not handled.
    write_access = (1 << 1) | sum(1 << bit for bit in range(4, 15))
    # BIND_TCP and CONNECT_TCP. No rules grant either access.
    attributes = (ctypes.c_uint64 * 2)(write_access, 3)
    fd = libc.syscall(create, ctypes.byref(attributes), ctypes.sizeof(attributes), 0)
    if fd < 0:
        raise RuntimeError("Cannot create sandbox")
    try:
        if libc.prctl(no_new_privs, 1, 0, 0, 0) or libc.syscall(restrict_self, fd, 0):
            raise RuntimeError("Cannot enter sandbox")
    finally:
        os.close(fd)
