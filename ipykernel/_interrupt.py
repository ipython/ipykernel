"""Escalation for interrupts that the running code refuses to honour."""

# Copyright (c) IPython Development Team.
# Distributed under the terms of the Modified BSD License.
from __future__ import annotations

import contextvars
import dis
import enum
import signal
import sys
import threading
import time
import typing as t
from pathlib import Path
from types import CodeType, FrameType

# sys.monitoring leaves tool ids 3 and 4 free for general use
TOOL_ID = 4
TOOL_NAME = "ipykernel-interrupt"

#: seconds before the notice, so that code that cleans up and re-raises gets none
SETTLE = 0.5

MESSAGE = (
    "The running code caught the interrupt and kept going. "
    "Interrupt again within {window:g} seconds to force it to stop."
)

# get(): the import must not fail on an interpreter with other opcodes
_PUSH_EXC_INFO = dis.opmap.get("PUSH_EXC_INFO")
_POP_EXCEPT = dis.opmap.get("POP_EXCEPT")
_RERAISE = dis.opmap.get("RERAISE")
_RETURNS = {dis.opmap[name] for name in ("RETURN_VALUE", "RETURN_CONST") if name in dis.opmap}
_JUMPS = {
    dis.opmap[name]
    for name in ("JUMP_FORWARD", "JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT")
    if name in dis.opmap
}

_available = sys.version_info >= (3, 12) and None not in (_PUSH_EXC_INFO, _POP_EXCEPT, _RERAISE)


class ForcedInterrupt(BaseException):
    """Interrupt forced through code that caught the one before.

    Not a :exc:`KeyboardInterrupt`, so that ``except KeyboardInterrupt`` does not catch it.
    """


def _line_of(code: CodeType, offset: int) -> int:
    """Return the line of ``offset``, or the next line: a handler entry has none."""
    after: tuple[int, int] | None = None
    for start, end, line in code.co_lines():
        if line is None:
            continue
        if start <= offset < end:
            return line
        if start >= offset and (after is None or start < after[0]):
            after = (start, line)
    return after[1] if after is not None else code.co_firstlineno


class _Swallow:
    """A handler that ended without raising, and the cleanup to run before the raise.

    A ``return``, ``break`` or ``continue`` in the handler leaves the ``with``
    and ``finally`` blocks around it. The compiler copies their cleanup between
    the ``POP_EXCEPT`` and the jump, outside of those blocks, so a raise in that
    copy would skip the rest of it.
    """

    def __init__(self, code: CodeType, handler: int, popped_at: int) -> None:
        self._bytecode = dis.Bytecode(code)
        # in every version since 3.11, but not in the docs
        entries = self._bytecode.exception_entries  # type: ignore[attr-defined]
        self._entries: list[tuple[int, int, int]] = [(e.start, e.end, e.target) for e in entries]
        self._jumps: dict[int, int] | None = None
        self._popped_at = popped_at
        # the raise waits for the end of `except ... as name`: name = None; del name
        ops = code.co_code[popped_at + 2 : popped_at + 8 : 2]
        deletes = [dis.opname[op].split("_")[0] for op in ops] == ["LOAD", "STORE", "DELETE"]
        self._name_deleted_at = popped_at + 8 if deletes else popped_at + 2
        # under the handler of the pop, the blocks clean up as the raise leaves them
        self._unwinding = self._handler_of(self._name_deleted_at) != self._handler_of(popped_at)
        # the block that unwinds the handler on a raise comes after all of its code
        end = self._handler_of(handler)
        self._handler_end = len(code.co_code) if end is None else end

    def runs_cleanup(self, op: int, offset: int) -> bool:
        """Whether the instruction ``op`` at ``offset`` must run before the raise."""
        if offset < self._name_deleted_at:
            return True
        if not self._unwinding or op in _RETURNS:
            return False
        target = self._jump_target(offset) if op in _JUMPS else None
        if target is None:
            return True
        # a jump inside the handler code is part of the cleanup, such as a loop
        return self._popped_at < target < self._handler_end

    def _handler_of(self, offset: int) -> int | None:
        for start, end, target in self._entries:
            if start <= offset < end:
                return target
        return None

    def _jump_target(self, offset: int) -> int | None:
        if self._jumps is None:
            # 1 to 2 ms for 100 lines, so only a jump out of a handler pays it
            self._jumps = {i.offset: i.argval for i in self._bytecode if i.opcode in _JUMPS}
        return self._jumps.get(offset)


def _cut_traceback(exception: BaseException, frame: FrameType) -> None:
    """End the traceback at ``frame``, to hide the SIGINT handler and the callbacks."""
    tb = exception.__traceback__
    while tb is not None:
        if tb.tb_frame is frame:
            tb.tb_next = None
            return
        tb = tb.tb_next


def _kernel_dirs() -> tuple[str, ...]:
    """Directories whose code is the kernel's own, not the user's."""
    # no resolve(): co_filename keeps the symlinks
    dirs = {str(Path(__file__).parent)}
    for name in ("IPython", "asyncio"):
        module = sys.modules.get(name)
        path = getattr(module, "__file__", None)
        if path:
            dirs.add(str(Path(path).parent))
    return tuple(dirs)


_INTERRUPT_TYPES: tuple[type[BaseException], ...] = (KeyboardInterrupt, ForcedInterrupt)


class _Phase(enum.Enum):
    """Where a message handler is between the first interrupt and a forced one."""

    #: waiting for the user's code to catch an interrupt
    ARMED = enum.auto()
    #: the user's code caught an interrupt, and the notice goes out after ``settle`` seconds
    CAUGHT = enum.auto()
    #: the notice is out, and an interrupt within ``window`` seconds is forced through
    NOTICE_SENT = enum.auto()
    #: each handler that swallows the interrupt is followed, and the interrupt raised after it
    FORCING = enum.auto()


class _DefaultIntHandler:
    """What :func:`signal.default_int_handler` does, after a call to ``note``.

    Trio and Twisted put their own SIGINT handler in place only when they find
    the default one, so this compares equal to it.
    """

    def __init__(self, note: t.Callable[[FrameType | None], None]) -> None:
        self._note = note

    def __call__(self, signum: int, frame: FrameType | None) -> None:
        self._note(frame)
        signal.default_int_handler(signum, frame)

    def __eq__(self, other: object) -> bool:
        return other is self or other is signal.default_int_handler

    def __hash__(self) -> int:
        return hash(signal.default_int_handler)


class InterruptEscalator:
    """Notice that the running code swallowed an interrupt, and force the next one through.

    After the notice, each ``except`` block that catches the next interrupt runs to its end,
    and :exc:`ForcedInterrupt` is raised after the block that swallows it.
    ``window`` and ``settle`` are in seconds.
    Needs Python 3.12. On older versions every method here does nothing.
    """

    def __init__(
        self,
        report: t.Callable[[str], t.Any],
        window: float = 5.0,
        settle: float = SETTLE,
        code_name: t.Callable[[str], tuple[str, str] | None] | None = None,
    ) -> None:
        self.sigint_handler = _DefaultIntHandler(self.note_interrupt)
        self._report = report
        # IPython's format_code_name: ("Cell", "In[3]") for the file name of a cell
        self._code_name = code_name
        self.window = window
        self._settle = settle
        self._kernel_dirs = _kernel_dirs()
        self._thread_ident: int | None = None
        self._interrupt_types = _INTERRUPT_TYPES
        self._claimed = False
        self._watching = False
        self._phase = _Phase.ARMED
        self._notice_sent_at = 0.0
        self._timer: threading.Timer | None = None
        # where an interrupt was raised, until its traceback is cut there
        self._raised_in: FrameType | None = None
        # the line that ran when the forced interrupt arrived
        self._arrived: tuple[CodeType, int] | None = None
        # the handler that is followed to see whether it swallows
        self._code: CodeType | None = None
        self._bytecode = b""
        self._frame: FrameType | None = None
        self._handler = 0
        self._depth = 0
        self._swallowed: _Swallow | None = None
        # what the followed frame caught last, and what left a followed handler
        # in place of the interrupt, as Abort does in Click
        self._handled: BaseException | None = None
        self._replacement: BaseException | None = None

    @property
    def available(self) -> bool:
        """Whether escalation can run at all on this interpreter."""
        return _available

    # -- called from the thread that runs user code -----------------------

    def start(self) -> None:
        """Arm for the message handler that is about to run."""
        if not _available:
            return
        self._thread_ident = threading.get_ident()
        self._reset()

    def stop(self) -> None:
        """Disarm once the message handler is done."""
        if not _available or threading.get_ident() != self._thread_ident:
            # a subshell thread also ends its message handlers with this call
            return
        self._thread_ident = None
        self._reset()

    def note_interrupt(
        self,
        frame: FrameType | None = None,
        arrives_as: type[BaseException] | None = None,
    ) -> None:
        """Record that an interrupt is being delivered.

        ``frame`` is where the caller is about to raise KeyboardInterrupt.
        A caller that delivers the interrupt in another way, such as the
        cancellation of a task, names the exception with ``arrives_as``.
        Runs inside the SIGINT handler, so it must not raise.
        """
        if not _available or self._thread_ident is None:
            return
        # the interrupt can arrive while one of the callbacks below runs
        while frame is not None and frame.f_globals is globals():
            frame = frame.f_back
        self._raised_in = frame
        if arrives_as is not None and arrives_as not in self._interrupt_types:
            self._interrupt_types = (*self._interrupt_types, arrives_as)
        if self._phase is _Phase.NOTICE_SENT:
            if time.monotonic() - self._notice_sent_at <= self.window:
                self._arrived = self._arrival(frame)
                self._phase = _Phase.FORCING
            else:
                self._phase = _Phase.ARMED
        self._watch(True)

    # -- sys.monitoring ---------------------------------------------------

    def _on_exception_handled(self, code: CodeType, offset: int, exception: BaseException) -> None:
        if threading.get_ident() != self._thread_ident:
            return
        if self._frame is not None and sys._getframe(1) is self._frame:
            self._handled = exception
        if not isinstance(exception, self._interrupt_types) and exception is not self._replacement:
            if self._phase is _Phase.NOTICE_SENT:
                # no interrupt is on its way between the notice and the next one
                self._watch(False)
            return
        frame, self._raised_in = self._raised_in, None
        if frame is not None:
            _cut_traceback(exception, frame)
        if code.co_filename.startswith(self._kernel_dirs):
            # the kernel, IPython's run_code and asyncio catch interrupts on purpose
            return
        if self._phase is _Phase.FORCING:
            self._follow(code, offset, sys._getframe(1))
        elif self._phase is _Phase.ARMED:
            self._phase = _Phase.CAUGHT
            # the report runs with the context variables of the request, such as its parent message
            notice = contextvars.copy_context().run
            self._timer = threading.Timer(self._settle, notice, (self._send_notice,))
            self._timer.daemon = True
            self._timer.start()

    def _follow(self, code: CodeType, offset: int, frame: FrameType) -> None:
        """Watch the handler at ``offset`` of ``frame`` until it ends."""
        mon = sys.monitoring
        if code is not self._code:
            self._unfollow()
            self._code = code
            self._bytecode = code.co_code
            mon.set_local_events(TOOL_ID, code, mon.events.INSTRUCTION)
        self._frame = frame
        self._handler = offset
        self._depth = 0
        self._swallowed = None

    def _unfollow(self) -> None:
        code, self._code = self._code, None
        self._frame = None
        self._handled = None
        if code is not None:
            sys.monitoring.set_local_events(TOOL_ID, code, 0)

    def _on_instruction(self, code: CodeType, offset: int) -> None:
        if sys._getframe(1) is not self._frame:
            # another call of the same function
            return
        op = self._bytecode[offset]
        if self._swallowed is not None:
            if self._swallowed.runs_cleanup(op, offset):
                return
            msg = self._message(code, _line_of(code, self._handler))
            self._raised_in = self._frame
            self._unfollow()
            raise ForcedInterrupt(msg)
        if op == _PUSH_EXC_INFO:
            self._depth += 1
        elif op == _POP_EXCEPT:
            # nested handlers push and pop too: only the outermost pop counts
            self._depth -= 1
            if self._depth <= 0:
                if self._bytecode[offset + 2] == _RERAISE:
                    # an exception leaves the handler: it stands for the interrupt
                    self._replacement = self._handled
                    self._unfollow()
                else:
                    # raise once the pop has restored the exception state
                    self._swallowed = _Swallow(code, self._handler, offset)
        elif op == _RERAISE and self._depth <= 0:
            self._unfollow()

    def _claim(self) -> bool:
        """Take the monitoring tool id, held from the first interrupt on."""
        mon = sys.monitoring
        if self._claimed:
            return True
        try:
            mon.use_tool_id(TOOL_ID, TOOL_NAME)
        except ValueError:
            return False
        mon.register_callback(TOOL_ID, mon.events.EXCEPTION_HANDLED, self._on_exception_handled)
        mon.register_callback(TOOL_ID, mon.events.INSTRUCTION, self._on_instruction)
        self._claimed = True
        return True

    def _watch(self, on: bool) -> None:
        """Turn the EXCEPTION_HANDLED event on or off."""
        mon = sys.monitoring
        if on:
            if not self._watching and self._claim():
                mon.set_events(TOOL_ID, mon.events.EXCEPTION_HANDLED)
                self._watching = True
        elif self._watching:
            mon.set_events(TOOL_ID, 0)
            self._watching = False

    def _release(self) -> None:
        """Give the tool id back; never from a callback of that tool id."""
        self._unfollow()
        self._watch(False)
        if self._claimed:
            mon = sys.monitoring
            mon.register_callback(TOOL_ID, mon.events.EXCEPTION_HANDLED, None)
            mon.register_callback(TOOL_ID, mon.events.INSTRUCTION, None)
            mon.free_tool_id(TOOL_ID)
            self._claimed = False

    # -- places in the code -----------------------------------------------

    def _cell_of(self, code: CodeType) -> str | None:
        """Name the cell that holds ``code``, such as ``Cell In[3]``."""
        name = self._code_name(code.co_filename) if self._code_name is not None else None
        return " ".join(name) if name is not None else None

    def _place(self, code: CodeType, line: int) -> str:
        """Name a line as IPython's tracebacks name a line of a cell: ``Cell In[3], line 5``."""
        place = f"{self._cell_of(code) or code.co_filename}, line {line}"
        if code.co_name != "<module>":
            place += f", in {code.co_qualname}()"
        return place

    def _message(self, code: CodeType, line: int) -> str:
        caught_at = self._place(code, line)
        if self._arrived is None:
            return f"interrupt was caught and ignored at {caught_at}"
        arrived_code, arrived_line = self._arrived
        if arrived_code is code:
            caught_at = f"line {line}"
        arrived_at = self._place(arrived_code, arrived_line)
        return f"interrupt at {arrived_at} was caught and ignored at {caught_at}"

    def _arrival(self, frame: FrameType | None) -> tuple[CodeType, int] | None:
        """Find the line of the innermost cell that ran when the interrupt arrived."""
        innermost = frame
        while frame is not None and self._cell_of(frame.f_code) is None:
            frame = frame.f_back
        frame = frame or innermost
        if frame is None or frame.f_lineno is None:
            return None
        return frame.f_code, frame.f_lineno

    # -- timers -----------------------------------------------------------

    def _send_notice(self) -> None:
        """Tell the user a second interrupt will be forced through."""
        if self._phase is not _Phase.CAUGHT:
            # the handler finished: the interrupt did its job after all
            return
        self._notice_sent_at = time.monotonic()
        self._phase = _Phase.NOTICE_SENT
        try:
            self._report(MESSAGE.format(window=self.window))
        except Exception:  # noqa: S110
            pass

    def _reset(self) -> None:
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
            # a notice under way would set the phase of the next message handler
            timer.join()
        self._release()
        self._phase = _Phase.ARMED
        self._raised_in = None
        self._arrived = None
        self._interrupt_types = _INTERRUPT_TYPES
        self._replacement = None
