"""Tests for escalating an interrupt that the running code ignores."""

# Copyright (c) IPython Development Team.
# Distributed under the terms of the Modified BSD License.
from __future__ import annotations

import _thread
import os
import queue
import signal
import sys
import threading
import time
from contextlib import contextmanager

import IPython
import pytest

from ipykernel._interrupt import MESSAGE, ForcedInterrupt, InterruptEscalator

from .utils import TIMEOUT, assemble_output, get_reply, new_kernel

pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 12), reason="escalation needs sys.monitoring"
)

SETTLE = 0.1
WINDOW = 2.0

SOURCE = """
def swallow_forever(state):
    while True:
        try:
            time.sleep(0.005)
        except BaseException:
            state["caught"] += 1


def swallow_until(state, deadline):
    while time.monotonic() < deadline and not state.get("done"):
        try:
            time.sleep(0.005)
        except BaseException:
            state["caught"] += 1


def cleanup_and_reraise(state):
    try:
        while True:
            time.sleep(0.005)
    except KeyboardInterrupt:
        state["cleaned"] += 1
        raise


def never_catches(state):
    while True:
        time.sleep(0.005)


def swallow_around_a_loop(state, deadline):
    while True:
        try:
            while True:
                if time.monotonic() > deadline:
                    return
                time.sleep(0.005)
        except BaseException:
            state["caught"] += 1


def swallow_twice(state, deadline):
    while time.monotonic() < deadline:
        try:
            swallow_until(state, deadline)
        except BaseException:
            state["caught outside"] += 1


def swallow_in_a_context(state, context):
    while True:
        try:
            with context:
                time.sleep(0.005)
        except BaseException:
            state["caught"] += 1


def swallow_with_finally(state):
    while True:
        try:
            try:
                state["entered"] += 1
                time.sleep(0.005)
            finally:
                state["left"] += 1
        except BaseException:
            state["caught"] += 1


def continue_in_a_context(state, context):
    while True:
        with context:
            try:
                time.sleep(0.005)
            except BaseException:
                state["caught"] += 1
                continue


def break_in_a_context(state, context):
    while True:
        while True:
            with context:
                try:
                    time.sleep(0.005)
                except BaseException:
                    state["caught"] += 1
                    break


def return_in_a_context(state, context):
    def wait():
        with context:
            try:
                time.sleep(0.005)
            except BaseException:
                state["caught"] += 1
                return

    while True:
        wait()


def continue_in_a_try_with_finally(state, context):
    while True:
        try:
            try:
                state["entered"] += 1
                time.sleep(0.005)
            except BaseException:
                state["caught"] += 1
                continue
        finally:
            with context:
                state["closing"] = True
            state["left"] += 1


def swallow_converted(state, deadline):
    while time.monotonic() < deadline:
        try:
            try:
                time.sleep(0.005)
            except KeyboardInterrupt:
                raise RuntimeError("aborted") from None
        except Exception:
            state["caught"] += 1


def run_code(function, *args):
    try:
        function(*args)
    except BaseException as error:
        return error
"""


def _namespace(filename):
    namespace = {"time": time}
    exec(compile(SOURCE, filename, "exec"), namespace)  # noqa: S102
    return namespace


#: the same code twice, once claiming to be a notebook cell and once claiming
#: to be part of IPython, which is how the escalator tells them apart
USER = _namespace("<user cell>")
KERNEL = _namespace(os.path.join(os.path.dirname(IPython.__file__), "pretend.py"))

#: catches as IPython does, which ends the escalation
run_code = KERNEL["run_code"]


@contextmanager
def escalator(settle=SETTLE, window=WINDOW, on_report=None):
    """Arm an escalator on the real SIGINT path, as pre_handler_hook does.

    A test acts on a notice through ``on_report``, in place of a fixed delay.
    """
    reports: list[str] = []

    def report(message):
        reports.append(message)
        if on_report is not None:
            on_report(message)

    esc = InterruptEscalator(report=report, settle=settle, window=window)
    saved = signal.signal(signal.SIGINT, esc.sigint_handler)
    esc.start()
    try:
        yield reports
    finally:
        esc.stop()
        signal.signal(signal.SIGINT, saved)


def _interrupt_in(delay):
    """Ask the main thread to run its SIGINT handler, as SIGINT would."""
    timer = threading.Timer(delay, _thread.interrupt_main)
    timer.daemon = True
    timer.start()
    return timer


@contextmanager
def forced_interrupt():
    """Interrupt in 0.2 s, and again as soon as the notice is out."""
    with escalator(on_report=lambda message: _thread.interrupt_main()) as reports:
        _interrupt_in(0.2)
        yield reports


def test_second_interrupt_forces_the_cell_to_stop():
    state = {"caught": 0}
    with forced_interrupt() as reports:
        error = run_code(USER["swallow_forever"], state)
    assert reports == [MESSAGE.format(window=WINDOW)]
    assert isinstance(error, ForcedInterrupt)
    assert "<user cell>" in str(error)
    assert "swallow_forever" in str(error)
    assert state["caught"] == 2


def test_forced_interrupt_leaves_a_try_around_a_loop():
    state = {"caught": 0}
    with forced_interrupt():
        error = run_code(USER["swallow_around_a_loop"], state, time.monotonic() + 2)
    assert isinstance(error, ForcedInterrupt)
    assert state["caught"] == 2


def test_forced_interrupt_leaves_an_outer_handler():
    state = {"caught": 0, "caught outside": 0}
    with forced_interrupt():
        error = run_code(USER["swallow_twice"], state, time.monotonic() + 2)
    assert isinstance(error, ForcedInterrupt)
    assert state == {"caught": 2, "caught outside": 1}


def test_forced_interrupt_leaves_a_handler_of_the_exception_that_replaced_it():
    state = {"caught": 0}
    with forced_interrupt():
        error = run_code(USER["swallow_converted"], state, time.monotonic() + 2)
    assert isinstance(error, ForcedInterrupt)
    assert state["caught"] == 2


def test_forced_interrupt_leaves_a_context_manager():
    lock = threading.Lock()
    with forced_interrupt():
        error = run_code(USER["swallow_in_a_context"], {"caught": 0}, lock)
    assert isinstance(error, ForcedInterrupt)
    assert not lock.locked()


def test_forced_interrupt_runs_finally():
    state = {"caught": 0, "entered": 0, "left": 0}
    with forced_interrupt():
        error = run_code(USER["swallow_with_finally"], state)
    assert isinstance(error, ForcedInterrupt)
    assert state["left"] == state["entered"]


@pytest.mark.parametrize(
    "function", ["continue_in_a_context", "break_in_a_context", "return_in_a_context"]
)
def test_forced_interrupt_exits_a_context_that_the_handler_jumps_out_of(function):
    lock = threading.Lock()
    with forced_interrupt():
        error = run_code(USER[function], {"caught": 0}, lock)
    assert isinstance(error, ForcedInterrupt)
    assert not lock.locked()


def test_forced_interrupt_runs_a_finally_that_the_handler_jumps_out_of():
    state = {"caught": 0, "entered": 0, "left": 0}
    with forced_interrupt():
        error = run_code(USER["continue_in_a_try_with_finally"], state, threading.Lock())
    assert isinstance(error, ForcedInterrupt)
    assert state["left"] == state["entered"]


def test_one_interrupt_only_warns():
    """A single ignored interrupt is reported, and the code keeps running."""
    state = {"caught": 0}
    with escalator(on_report=lambda message: state.update(done=True)) as reports:
        _interrupt_in(0.2)
        USER["swallow_until"](state, time.monotonic() + 10)
    assert reports == [MESSAGE.format(window=WINDOW)]
    assert state["caught"] == 1


def test_catching_to_clean_up_and_re_raising_is_quiet():
    state = {"cleaned": 0}
    with escalator(settle=0.5) as reports:
        _interrupt_in(0.2)
        with pytest.raises(KeyboardInterrupt):
            USER["cleanup_and_reraise"](state)
    assert reports == []
    assert state["cleaned"] == 1


def test_an_honoured_interrupt_is_quiet():
    with escalator() as reports:
        _interrupt_in(0.2)
        with pytest.raises(KeyboardInterrupt):
            USER["never_catches"]({})
    assert reports == []


def test_a_request_that_ends_on_another_thread_leaves_the_escalator_armed():
    state = {"caught": 0}
    esc = InterruptEscalator(report=lambda message: state.update(done=True), settle=SETTLE)
    saved = signal.signal(signal.SIGINT, esc.sigint_handler)
    esc.start()
    try:
        # a subshell thread runs post_handler_hook as well
        subshell = threading.Thread(target=esc.stop)
        subshell.start()
        subshell.join()
        _interrupt_in(0.2)
        USER["swallow_until"](state, time.monotonic() + 2)
    finally:
        esc.stop()
        signal.signal(signal.SIGINT, saved)
    assert state.get("done")


def test_the_signal_handler_passes_for_the_default_one():
    """Trio and Twisted handle SIGINT themselves only when they find the default handler."""
    handler = InterruptEscalator(report=print).sigint_handler
    assert handler == signal.default_int_handler


def test_a_catch_inside_the_kernel_is_quiet():
    """IPython's own ``except`` means the interrupt worked, not that it was lost."""
    state = {"caught": 0}
    with escalator() as reports:
        _interrupt_in(0.2)
        KERNEL["swallow_until"](state, time.monotonic() + 0.6)
    assert reports == []
    assert state["caught"] == 1


def test_escalation_window_closes():
    """Once the window has passed, the next interrupt starts again from scratch."""
    state = {"caught": 0}
    window = 0.4

    def on_report(message):
        if state["caught"] == 1:
            _interrupt_in(window + 0.2)
        else:
            state["done"] = True

    with escalator(window=window, on_report=on_report) as reports:
        _interrupt_in(0.2)
        USER["swallow_until"](state, time.monotonic() + 10)
    assert state["caught"] == 2
    assert len(reports) == 2


CELL = """
import time
swallowed = 0
print("started")
while True:
    try:
        time.sleep(0.05)
    except BaseException:
        swallowed += 1
"""


def _wait_for_stream(kc, name, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            msg = kc.get_iopub_msg(timeout=0.5)
        except queue.Empty:
            continue
        if msg["msg_type"] == "stream" and msg["content"]["name"] == name:
            return msg["content"]["text"]
    return ""


def _wait_for_stderr(kc, timeout=20):
    return _wait_for_stream(kc, "stderr", timeout)


def test_an_interrupt_shows_no_kernel_frames():
    with new_kernel() as kc:
        msg_id = kc.execute("print('started')\nwhile True: pass")
        assert _wait_for_stream(kc, "stdout") == "started\n"
        kc.parent.interrupt_kernel()
        reply = get_reply(kc, msg_id, TIMEOUT)
    assert reply["content"]["ename"] == "KeyboardInterrupt"
    traceback = "".join(reply["content"]["traceback"])
    assert "ipkernel.py" not in traceback
    assert "interrupt.py" not in traceback


def test_trio_handles_the_interrupt_itself():
    pytest.importorskip("trio")
    code = """
import trio

async def main():
    try:
        print("started")
        await trio.sleep_forever()
    finally:
        print("cleaned up")

trio.run(main)
"""
    with new_kernel() as kc:
        msg_id = kc.execute(code)
        assert _wait_for_stream(kc, "stdout") == "started\n"
        kc.parent.interrupt_kernel()
        assert _wait_for_stream(kc, "stdout") == "cleaned up\n"
        reply = get_reply(kc, msg_id, TIMEOUT)
    assert reply["content"]["ename"] == "KeyboardInterrupt"


def test_blocking_code_in_an_async_cell_is_interrupted():
    code = """
import time

async def block():
    print("started")
    time.sleep(3)

await block()
"""
    with new_kernel() as kc:
        msg_id = kc.execute(code)
        assert _wait_for_stream(kc, "stdout") == "started\n"
        kc.parent.interrupt_kernel()
        reply = get_reply(kc, msg_id, TIMEOUT)
    assert reply["content"]["status"] == "error"
    assert reply["content"]["ename"] == "KeyboardInterrupt"
    assert "ipykernel" not in "".join(reply["content"]["traceback"])


def test_blocking_tasks_of_an_async_cell_are_interrupted():
    code = """
import asyncio
import time

async def block(i):
    time.sleep(0.5)
    print(i)

print("started")
await asyncio.gather(*[asyncio.create_task(block(i)) for i in range(6)])
"""
    with new_kernel() as kc:
        msg_id = kc.execute(code)
        assert _wait_for_stream(kc, "stdout") == "started\n"
        kc.parent.interrupt_kernel()
        stdout, _ = assemble_output(kc.get_iopub_msg, parent_msg_id=msg_id, raise_error=False)
        reply = get_reply(kc, msg_id, TIMEOUT)
    assert reply["content"]["ename"] == "CancelledError"
    assert "5" not in stdout


def test_forced_interrupt_of_an_async_cell():
    code = """
import asyncio

print("started")
while True:
    try:
        await asyncio.sleep(0.05)
    except BaseException:
        pass
"""
    with new_kernel() as kc:
        km = kc.parent
        msg_id = kc.execute(code)
        assert _wait_for_stream(kc, "stdout") == "started\n"

        km.interrupt_kernel()
        assert "Interrupt again" in _wait_for_stderr(kc, timeout=5)

        km.interrupt_kernel()
        reply = get_reply(kc, msg_id, TIMEOUT)
    assert reply["content"]["ename"] == "ForcedInterrupt"


ASYNC_FINALLY = """
import asyncio

entered = left = 0
print("started")
while True:
    entered += 1
    try:
        try:
            await asyncio.sleep(0.05)
        except BaseException:
            continue
    finally:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        left += 1
"""


def test_forced_interrupt_of_an_async_cell_runs_a_finally_that_awaits():
    with new_kernel() as kc:
        km = kc.parent
        msg_id = kc.execute(ASYNC_FINALLY)
        assert _wait_for_stream(kc, "stdout") == "started\n"

        km.interrupt_kernel()
        assert "Interrupt again" in _wait_for_stderr(kc, timeout=5)

        km.interrupt_kernel()
        reply = get_reply(kc, msg_id, TIMEOUT)
        assert reply["content"]["ename"] == "ForcedInterrupt"

        msg_id = kc.execute("print(entered - left)")
        assert _wait_for_stream(kc, "stdout") == "0\n"
        get_reply(kc, msg_id, TIMEOUT)


COMM = """
import time
from comm import create_comm

def swallow(msg):
    while True:
        try:
            time.sleep(0.05)
        except BaseException:
            pass

comm = create_comm(target_name="test")
comm.on_msg(swallow)
"""


def _wait_for_iopub(kc, msg_type, parent_id=None, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            msg = kc.get_iopub_msg(timeout=0.5)
        except queue.Empty:
            continue
        if msg["msg_type"] == msg_type and parent_id in (None, msg["parent_header"]["msg_id"]):
            return msg
    return None


def test_forced_interrupt_of_a_comm_handler_leaves_the_kernel_idle():
    with new_kernel() as kc:
        km = kc.parent
        kc.execute(COMM)
        comm_id = _wait_for_iopub(kc, "comm_open")["content"]["comm_id"]
        msg = kc.session.msg("comm_msg", {"comm_id": comm_id, "data": {}})
        kc.shell_channel.send(msg)
        msg_id = msg["header"]["msg_id"]
        assert _wait_for_iopub(kc, "status", msg_id)["content"]["execution_state"] == "busy"

        km.interrupt_kernel()
        assert "Interrupt again" in _wait_for_stderr(kc)

        km.interrupt_kernel()
        status = _wait_for_iopub(kc, "status", msg_id, timeout=5)
        assert status is not None
        assert status["content"]["execution_state"] == "idle"


def test_the_time_for_the_second_interrupt_is_configurable():
    with new_kernel(["--IPythonKernel.escalate_interrupts_within=30"]) as kc:
        kc.execute(CELL)
        assert _wait_for_stream(kc, "stdout") == "started\n"
        kc.parent.interrupt_kernel()
        assert "within 30 seconds" in _wait_for_stderr(kc)


def test_forced_interrupt_end_to_end():
    with new_kernel() as kc:
        km = kc.parent
        msg_id = kc.execute(CELL)
        assert _wait_for_stream(kc, "stdout") == "started\n"

        km.interrupt_kernel()
        assert "Interrupt again" in _wait_for_stderr(kc)

        km.interrupt_kernel()
        reply = get_reply(kc, msg_id, TIMEOUT)
        assert reply["content"]["status"] == "error"
        assert reply["content"]["ename"] == "ForcedInterrupt"
        assert "interrupt.py" not in "".join(reply["content"]["traceback"])

        # the kernel survives, and the handler ran for both interrupts
        msg_id = kc.execute("print(swallowed)")
        assert _wait_for_stream(kc, "stdout") == "2\n"
        get_reply(kc, msg_id, TIMEOUT)


WAIT_FOR_DATA = """\
import time

def wait_for_data():
    time.sleep(0.05)

print("started")
while True:
    try:
        wait_for_data()
    except BaseException:
        pass
"""


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (
            WAIT_FOR_DATA,
            "interrupt at {cell}, line 4, in wait_for_data() was caught and ignored at {cell}, line 10",
        ),
        (CELL, "interrupt at {cell}, line 6 was caught and ignored at line 7"),
    ],
)
def test_forced_interrupt_names_the_lines_of_the_cell(code, message):
    with new_kernel() as kc:
        km = kc.parent
        msg_id = kc.execute(code)
        assert _wait_for_stream(kc, "stdout") == "started\n"

        km.interrupt_kernel()
        assert "Interrupt again" in _wait_for_stderr(kc)

        km.interrupt_kernel()
        reply = get_reply(kc, msg_id, TIMEOUT)
    cell = f"Cell In[{reply['content']['execution_count']}]"
    assert reply["content"]["evalue"] == message.format(cell=cell)
