"""The lease a process holds on an async operation it runs.

A claim is fenced by ``(owner, attempt)``: every claim of a row increments its ``attempts``, so a
process whose lease expired and was claimed again can no longer write the row, even when the new
claim went to the same process.
"""

import os
import socket
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional

from idegym.api.exceptions import IdeGYMException

# Each uvicorn worker is a process of its own (spawned, so each computes its own pid), and must not
# renew or release the leases of its siblings in the same pod.
WORKER_ID = f"{os.environ.get('__POD_NAME') or socket.gethostname()}:{os.getpid()}"


@dataclass(frozen=True)
class Claim:
    operation_id: int
    owner: str
    attempt: int
    replayable: bool


current_claim: ContextVar[Optional[Claim]] = ContextVar("current_claim", default=None)


class LeaseLostError(IdeGYMException):
    """Raised when a write is fenced off because another claim of the operation superseded this one."""
