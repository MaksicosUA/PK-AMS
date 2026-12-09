"""Run one scoped operation. The supervisor owns its hard wall-clock limit."""

import json
import resource
import sys

from pydantic import ValidationError

from ..repository import ReadFailure
from .contracts import AccessDenied, FRAME_BYTES, PAYLOAD_BYTES, TOOLS, WorkRequest
from .service import perform, verify_output


def main() -> None:
    sys.dont_write_bytecode = True
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (3, 4))
    resource.setrlimit(resource.RLIMIT_AS, (384 * 1024 * 1024, 384 * 1024 * 1024))
    try:
        raw = sys.stdin.buffer.read(FRAME_BYTES + 1)
        if len(raw) > FRAME_BYTES:
            raise ValueError
        request = WorkRequest.model_validate_json(raw)
        args = TOOLS[request.name].input.model_validate(request.arguments)
        result = perform(request.policy, args)
        verify_output(request.policy, result, include_archived=args.include_archived)
        output = json.dumps({"result": result.model_dump(mode="json")}, ensure_ascii=False).encode()
        if len(output) > PAYLOAD_BYTES:
            output = b'{"error":"limit_exceeded"}'
    except AccessDenied:
        output = b'{"error":"not_found"}'
    except (ValidationError, ValueError, ReadFailure):
        output = b'{"error":"invalid_arguments"}'
    except Exception:
        output = b'{"error":"unavailable"}'
    sys.stdout.buffer.write(output + b"\n")


if __name__ == "__main__":
    main()
