"""
backend/quiet_window.py — the decision-window rule for module LOCK WAITS.

main._decision_quiet checks the clock when a background job FIRES.  The jobs
then wait for their module locks (eventcal/jobs.py and history/jobs.py up to
30 min, eventcal/alerts.py up to 10 min), so a wake shortly before the window
could otherwise start DB work inside it.  While a guarded job runs, the guard
arms this thread's context and every lock acquire goes through acquire():

  * the wait is capped at the time left to the next window start (so it can
    never extend into the window); a wait that hits that cap gives up;
  * right after the lock is taken the window is re-checked; inside it the
    lock is released at once.

Either way the acquire returns False and marks the context DEFERRED: the
job takes its usual "lock not acquired" path (no DB work), every later
acquire in the same run returns False at once, and the guard schedules the
one coalesced deferred run at the window end, exactly as for a fire inside
the window.  Without an armed context (tests, CLI, a scheduler that is not
running) acquire() is the plain timed acquire.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Callable, Optional

_ctx = threading.local()


class _Armed:
    def __init__(self, job_id: str, seconds_to_start: Callable[[], Optional[float]], inside: Callable[[], bool]):
        self.job_id = job_id
        self.seconds_to_start = seconds_to_start
        self.inside = inside
        self.deferred: Optional[str] = None


@contextmanager
def armed(job_id: str, seconds_to_start: Callable[[], Optional[float]], inside: Callable[[], bool]):
    """Arm this thread for one guarded run.  `seconds_to_start()` -> seconds to
    the next window start (None: none within any lock wait); `inside()` ->
    whether the clock is inside the window now.  Yields the context; its
    `deferred` is the reason when an acquire deferred the run."""
    prev = getattr(_ctx, "cur", None)
    cur = _Armed(job_id, seconds_to_start, inside)
    _ctx.cur = cur
    try:
        yield cur
    finally:
        _ctx.cur = prev


def deferred() -> Optional[str]:
    cur = getattr(_ctx, "cur", None)
    return cur.deferred if cur is not None else None


def acquire(lock, wait_s: float, job: str) -> bool:
    cur = getattr(_ctx, "cur", None)
    if cur is None:
        return lock.acquire(timeout=wait_s)
    if cur.deferred:
        return False
    try:
        left = cur.seconds_to_start()
    except Exception:                                      # a failing clock never costs the run
        left = None
    capped = left is not None and left < wait_s
    if not lock.acquire(timeout=max(0.0, left) if capped else wait_s):
        if capped:
            cur.deferred = f"{job}: the lock wait reached the decision window start"
        return False
    try:
        inside = cur.inside()
    except Exception:
        inside = False
    if inside:
        lock.release()
        cur.deferred = f"{job}: the lock was acquired inside the decision window"
        return False
    return True


__all__ = ["armed", "acquire", "deferred"]
