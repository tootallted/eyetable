"""Sending a lot of rows: read from the database as fast as it gives them, sent as fast as they're taken.

The rows wait in a temporary file between the two, so a slow reader doesn't hold a database query open, or
keep others waiting for the limited role's turn, and nothing big sits in memory."""

from __future__ import annotations

import logging
import tempfile
import threading
from collections.abc import Callable, Iterator
from typing import Any

log = logging.getLogger(__name__)
IN_MEMORY = 8 * 1024 * 1024
STILL_WAITING_S = 15


def stream(read: Callable[[Any], None], start: str, lines: Callable[[list[Any], int], str], end: str, skip: int,
           done: Callable[[], None]) -> Iterator[bytes]:
    """`start`, the rows written by lines(rows, number of the first), then `end`. `read(sink)` runs in a thread.
    Spaces go out while the database is still thinking (JSON allows them there), so nothing in between gives up
    waiting. If reading fails part way the answer breaks off: it's never quietly short."""
    ready, state = threading.Condition(), {"written": 0, "finished": False, "problem": None, "left": False}
    spool: Any = tempfile.SpooledTemporaryFile(max_size=IN_MEMORY)

    class Left(Exception):
        pass

    def work() -> None:
        seen = 0

        def sink(columns: list[str], rows: list[Any]) -> None:
            nonlocal seen
            drop, first = max(0, skip - seen), max(seen, skip)
            seen += len(rows)
            text = lines(rows[drop:], first) if len(rows) > drop else ""
            if text:
                data = (("," if first > skip else "") + text).encode()
                with ready:
                    if state["left"]:
                        raise Left
                    spool.seek(0, 2)
                    spool.write(data)
                    state["written"] += len(data)
                    ready.notify()

        try:
            read(sink)
        except Exception as exc:
            if not state["left"]:
                log.warning("a big read failed: %s", exc)
            state["problem"] = exc
        finally:
            with ready:
                state["finished"] = True
                ready.notify()
                if state["left"]:
                    spool.close()
            done()

    threading.Thread(target=work, name="eyetable-export", daemon=True).start()
    sent = 0
    try:
        yield start.encode()
        while True:
            with ready:
                ready.wait_for(lambda: state["written"] > sent or state["finished"], timeout=STILL_WAITING_S)
                spool.seek(sent)
                data = spool.read(256 * 1024)
                over = state["finished"] and sent + len(data) >= state["written"]
            sent += len(data)
            if data:
                yield data
            elif not over:
                yield b" "
            if over:
                break
        if state["problem"] is not None:
            raise RuntimeError("the rows couldn't all be read") from state["problem"]
        yield end.encode()
    finally:
        with ready:
            state["left"] = True
            if state["finished"]:
                spool.close()
