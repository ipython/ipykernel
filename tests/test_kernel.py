"""test the IPython Kernel"""

# Copyright (c) IPython Development Team.
# Distributed under the terms of the Modified BSD License.

import ast
import os.path
import platform
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from subprocess import Popen
from tempfile import TemporaryDirectory

import IPython
import psutil
import pytest
from IPython.paths import locate_profile

from .utils import (
    TIMEOUT,
    assemble_output,
    execute,
    flush_channels,
    get_reply,
    kernel,
    new_kernel,
    wait_for_idle,
)


def _check_master(kc, expected=True, stream="stdout"):
    execute(kc=kc, code="import sys")
    flush_channels(kc)
    _msg_id, _content = execute(kc=kc, code="print(sys.%s._is_master_process())" % stream)
    stdout, _stderr = assemble_output(kc.get_iopub_msg)
    assert stdout.strip() == repr(expected)


def _check_status(content):
    """If status=error, show the traceback"""
    if content["status"] == "error":
        raise AssertionError("".join(["\n"] + content["traceback"]))


# printing tests


def test_simple_print():
    """simple print statement in kernel"""
    with kernel() as kc:
        _msg_id, _content = execute(kc=kc, code="print('hi')")
        stdout, stderr = assemble_output(kc.get_iopub_msg)
        assert stdout == "hi\n"
        assert stderr == ""
        _check_master(kc, expected=True)


def test_async_cell_waiting_for_comm_reply():
    with new_kernel() as kc:
        msg_id = kc.execute(
            """import asyncio, comm
reply = asyncio.get_running_loop().create_future()
widget = comm.create_comm(target_name='comm-reply-test')
widget.on_msg(lambda msg: reply.set_result(msg['content']['data']['value']))
result = await asyncio.wait_for(reply, 5)
assert result == 42
"""
        )
        while True:
            msg = kc.get_iopub_msg(timeout=10)
            if msg["msg_type"] == "error" and msg["parent_header"].get("msg_id") == msg_id:
                raise AssertionError("\n".join(msg["content"]["traceback"]))
            if msg["msg_type"] == "comm_open" and msg["parent_header"].get("msg_id") == msg_id:
                comm_id = msg["content"]["comm_id"]
                break

        next_msg_id = kc.execute("assert result == 42")
        kc.shell_channel.send(
            kc.session.msg("comm_msg", {"comm_id": comm_id, "data": {"value": 42}})
        )
        reply_msg = get_reply(kc, msg_id, timeout=10)
        assert reply_msg["content"]["status"] == "ok", reply_msg["content"]
        next_reply = get_reply(kc, next_msg_id, timeout=10)
        assert next_reply["content"]["status"] == "ok", next_reply["content"]


@pytest.mark.parametrize(
    ("code", "expect_error_status"),
    [
        ("1/0", True),
        (
            """
            class Test:
                def __repr__(self):
                    1 / 0

            Test()
            """,
            True,
        ),
        (
            """
            ip = get_ipython()
            try:
                1 / 0
            except:
                ip.showtraceback()
            """,
            False,
        ),
    ],
    ids=["runtime-error", "display-formatting-error", "explicit-showtraceback-ok"],
)
def test_execute_reply_error_status(code, expect_error_status):
    with kernel() as kc:
        msg_id, reply = execute(kc=kc, code=code)
        assemble_output(kc.get_iopub_msg, parent_msg_id=msg_id, raise_error=False)

        has_error_status = reply["status"] == "error"
        assert has_error_status is expect_error_status, reply


def collect_outputs(get_iopub_msg, parent_msg_id, timeout=5):
    """Collect outputs until we get an idle message

    Returns list of complete output messages.
    """
    while True:
        msg = get_iopub_msg(timeout=timeout)
        msg_type = msg["msg_type"]
        content = msg["content"]

        if (
            msg["parent_header"]["msg_id"] == parent_msg_id
            and msg_type == "status"
            and content["execution_state"] == "idle"
        ):
            # idle message signals end of output
            break
        elif msg["msg_type"] in {"stream", "display_data"}:
            yield msg
        elif msg["msg_type"] == "error":
            tb = "\n".join(msg["content"]["traceback"])
            raise RuntimeError(f"Error during execution: {tb}")
        else:
            # other output, ignored
            print(msg["msg_type"])


@pytest.mark.parametrize("explicit_parent", ["global", "thread-local", "none"])
def test_print_to_correct_cell_from_thread(explicit_parent: str):
    """should print to the current cell unless

    get_ipython().set_parent sets the thread-local parent and the global parent,
    which supersedes the default parent set by the current shell execution.

    get_ipython().set_thread_parent sets the thread-local parent for only the thread.
    """
    code = f"""\
        from contextvars import copy_context
        from threading import Event, Thread
        from time import sleep
        from IPython.display import display

        explicit_parent = "{explicit_parent}"
        parent = get_ipython().get_parent()

        cell_start_event = Event()
        cell_end_event = Event()

        def thread_target():
            if explicit_parent == "global":
                get_ipython().set_parent(parent)
            elif explicit_parent == "thread-local":
                reset_parent_token = get_ipython().set_thread_parent(parent)

            print("before", flush=True)
            display(1)
            cell_start_event.wait(timeout=10)
            cell_start_event.clear()

            print("during", flush=True)
            display(2)
            if explicit_parent == "thread-local":
                get_ipython().reset_thread_parent(reset_parent_token)
            cell_end_event.set()
            cell_start_event.wait(timeout=10)
            cell_start_event.clear()
            print("after", flush=True)
            display(3)

        # Free-threaded Python inherits the caller's context by default.
        thread = Thread(target=copy_context().run, args=(thread_target,))
        thread.start()
    """
    outputs = {}

    def add_output(msg):
        parent_id = msg["parent_header"]["msg_id"]
        if parent_id not in outputs:
            outputs[parent_id] = {
                "stdout": "",
                "stderr": "",
                "display_data": [],
            }
        cell_outputs = outputs[parent_id]
        msg_type = msg["header"]["msg_type"]
        content = msg["content"]
        if msg_type == "stream":
            cell_outputs[content["name"]] += content["text"]
        else:
            cell_outputs[msg_type].append(msg["content"]["data"]["text/plain"])

    with kernel() as kc:
        thread_msg_id = kc.execute(code)
        for msg in collect_outputs(kc.get_iopub_msg, thread_msg_id):
            add_output(msg)

        next_cell_msg_id = kc.execute("cell_start_event.set()\ncell_end_event.wait(timeout=10)")
        for msg in collect_outputs(kc.get_iopub_msg, next_cell_msg_id):
            add_output(msg)

        last_cell_msg_id = kc.execute("cell_start_event.set()\nthread.join()")
        for msg in collect_outputs(kc.get_iopub_msg, last_cell_msg_id):
            add_output(msg)
    if explicit_parent == "global":
        assert next_cell_msg_id not in outputs
        assert last_cell_msg_id not in outputs
        thread_cell_output = outputs[thread_msg_id]
        assert thread_cell_output["stdout"] == "before\nduring\nafter\n"
        assert thread_cell_output["display_data"] == ["1", "2", "3"]
    elif explicit_parent == "thread-local":
        assert next_cell_msg_id not in outputs
        thread_cell_output = outputs[thread_msg_id]
        assert thread_cell_output["stdout"] == "before\nduring\n"
        assert thread_cell_output["display_data"] == ["1", "2"]
        last_cell_output = outputs[last_cell_msg_id]
        assert last_cell_output["stdout"] == "after\n"
        assert last_cell_output["display_data"] == ["3"]
    else:
        thread_cell_output = outputs[thread_msg_id]
        assert thread_cell_output["stdout"] == "before\n"
        assert thread_cell_output["display_data"] == ["1"]
        next_cell_output = outputs[next_cell_msg_id]
        assert next_cell_output["stdout"] == "during\n"
        assert next_cell_output["display_data"] == ["2"]
        last_cell_output = outputs[last_cell_msg_id]
        assert last_cell_output["stdout"] == "after\n"
        assert last_cell_output["display_data"] == ["3"]


def test_print_to_correct_cell_from_child_thread():
    """should print to the cell that spawned the thread, not a subsequently run cell"""
    iterations = 5
    interval = 0.25
    code = f"""\
    from threading import Thread
    from time import sleep

    parent = get_ipython().get_parent()

    def child_target():
        get_ipython().set_thread_parent(parent)
        for i in range({iterations}):
            print(i, end='', flush=True)
            sleep({interval})

    def parent_target():
        sleep({interval})
        thread = Thread(target=child_target)
        thread.start()
        thread.join()

    Thread(target=parent_target).start()
    """
    with kernel() as kc:
        thread_msg_id = kc.execute(code)
        _ = kc.execute("pass")

        received = 0
        while received < iterations:
            msg = kc.get_iopub_msg(timeout=interval * 10)
            if msg["msg_type"] != "stream":
                continue
            content = msg["content"]
            assert content["name"] == "stdout"
            assert content["text"] == str(received)
            # this is crucial as the parent header decides to which cell the output goes
            assert msg["parent_header"]["msg_id"] == thread_msg_id
            received += 1


def test_print_to_correct_cell_from_asyncio():
    """should print to the cell that scheduled the task, not a subsequently run cell"""
    iterations = 5
    interval = 0.25
    code = f"""\
    import asyncio

    async def async_task():
        for i in range({iterations}):
            print(i, end='', flush=True)
            await asyncio.sleep({interval})

    loop = asyncio.get_event_loop()
    loop.create_task(async_task());
    """
    with kernel() as kc:
        thread_msg_id = kc.execute(code)
        _ = kc.execute("pass")

        received = 0
        while received < iterations:
            msg = kc.get_iopub_msg(timeout=interval * 10)
            if msg["msg_type"] != "stream":
                continue
            content = msg["content"]
            assert content["name"] == "stdout"
            assert content["text"] == str(received)
            # this is crucial as the parent header decides to which cell the output goes
            assert msg["parent_header"]["msg_id"] == thread_msg_id
            received += 1


@pytest.mark.skip(reason="Currently don't capture during test as pytest does its own capturing")
def test_capture_fd():
    """simple print statement in kernel"""
    with kernel() as kc:
        iopub = kc.iopub_channel
        _msg_id, _content = execute(kc=kc, code="import os; os.system('echo capsys')")
        stdout, stderr = assemble_output(iopub)
        assert stdout == "capsys\n"
        assert stderr == ""
        _check_master(kc, expected=True)


@pytest.mark.skip(reason="Currently don't capture during test as pytest does its own capturing")
def test_subprocess_peek_at_stream_fileno():
    with kernel() as kc:
        iopub = kc.iopub_channel
        _msg_id, _content = execute(
            kc=kc,
            code="import subprocess, sys; subprocess.run(['python', '-c', 'import os; os.system(\"echo CAP1\"); print(\"CAP2\")'], stderr=sys.stderr)",
        )
        stdout, stderr = assemble_output(iopub)
        assert stdout == "CAP1\nCAP2\n"
        assert stderr == ""
        _check_master(kc, expected=True)


def test_sys_path():
    """test that sys.path doesn't get messed up by default"""
    with kernel() as kc:
        _msg_id, _content = execute(kc=kc, code="import sys; print(repr(sys.path))")
        stdout, stderr = assemble_output(kc.get_iopub_msg)
    # for error-output on failure
    sys.stderr.write(stderr)

    sys_path = ast.literal_eval(stdout.strip())
    assert "" in sys_path


def test_sys_path_profile_dir():
    """test that sys.path doesn't get messed up when `--profile-dir` is specified"""

    with new_kernel(["--profile-dir", locate_profile("default")]) as kc:
        _msg_id, _content = execute(kc=kc, code="import sys; print(repr(sys.path))")
        stdout, stderr = assemble_output(kc.get_iopub_msg)
    # for error-output on failure
    sys.stderr.write(stderr)

    sys_path = ast.literal_eval(stdout.strip())
    assert "" in sys_path


# the subprocess print tests fail in pytest,
# but manual tests in notebooks work fine...


@pytest.mark.flaky(max_runs=3)
@pytest.mark.skipif(
    sys.platform in {"win32", "darwin"} or sys.version_info >= (3, 14),
    reason="test doesn't reliably reproduce subprocess output capture",
)
def test_subprocess_print():
    """printing from forked mp.Process"""
    with new_kernel() as kc:
        _check_master(kc, expected=True)
        flush_channels(kc)
        np = 5
        code = "\n".join(
            [
                "import time",
                "import multiprocessing as mp",
                "pool = [mp.Process(target=print, args=('hello', i,)) for i in range(%i)]" % np,
                "for p in pool: p.start()",
                "for p in pool: p.join()",
                "time.sleep(0.5),",
            ]
        )

        _msg_id, _content = execute(kc=kc, code=code)
        stdout, stderr = assemble_output(kc.get_iopub_msg)
        assert stdout.count("hello") == np, stdout
        for n in range(np):
            assert stdout.count(str(n)) == 1, stdout
        assert stderr == ""
        _check_master(kc, expected=True)
        _check_master(kc, expected=True, stream="stderr")


@pytest.mark.flaky(max_runs=3)
def test_subprocess_noprint():
    """mp.Process without print doesn't trigger iostream mp_mode"""
    with kernel() as kc:
        np = 5
        code = "\n".join(
            [
                "import multiprocessing as mp",
                "pool = [mp.Process(target=range, args=(i,)) for i in range(%i)]" % np,
                "for p in pool: p.start()",
                "for p in pool: p.join()",
            ]
        )

        _msg_id, _content = execute(kc=kc, code=code)
        stdout, stderr = assemble_output(kc.get_iopub_msg)
        assert stdout == ""
        assert stderr == ""

        _check_master(kc, expected=True)
        _check_master(kc, expected=True, stream="stderr")


@pytest.mark.flaky(max_runs=3)
@pytest.mark.skipif(
    sys.platform in {"win32", "darwin"} or sys.version_info >= (3, 14),
    reason="test doesn't reliably reproduce subprocess output capture",
)
def test_subprocess_error():
    """error in mp.Process doesn't crash"""
    with new_kernel() as kc:
        code = "\n".join(
            [
                "import multiprocessing as mp",
                "p = mp.Process(target=int, args=('hi',))",
                "p.start()",
                "p.join()",
            ]
        )

        _msg_id, _content = execute(kc=kc, code=code)
        stdout, stderr = assemble_output(kc.get_iopub_msg)
        assert stdout == ""
        assert "ValueError" in stderr

        _check_master(kc, expected=True)
        _check_master(kc, expected=True, stream="stderr")


# raw_input tests


def test_raw_input():
    """test input"""
    with kernel() as kc:
        input_f = "input"
        theprompt = "prompt> "
        code = f'print({input_f}("{theprompt}"))'
        kc.execute(code, allow_stdin=True)
        msg = kc.get_stdin_msg(timeout=TIMEOUT)
        assert msg["header"]["msg_type"] == "input_request"
        content = msg["content"]
        assert content["prompt"] == theprompt
        text = "some text"
        kc.input(text)
        reply = kc.get_shell_msg(timeout=TIMEOUT)
        assert reply["content"]["status"] == "ok"
        stdout, _stderr = assemble_output(kc.get_iopub_msg)
        assert stdout == text + "\n"


def test_save_history():
    # Saving history from the kernel with %hist -f was failing because of
    # unicode problems on Python 2.
    with kernel() as kc, TemporaryDirectory() as td:
        file = os.path.join(td, "hist.out")
        execute("a=1", kc=kc)
        wait_for_idle(kc)
        execute('b="abcþ"', kc=kc)
        wait_for_idle(kc)
        _, reply = execute("%hist -f " + file, kc=kc)
        assert reply["status"] == "ok"
        with open(file, encoding="utf-8") as f:
            content = f.read()
        assert "a=1" in content
        assert 'b="abcþ"' in content


def test_smoke_faulthandler():
    pytest.importorskip("faulthandler", reason="this test needs faulthandler")
    with kernel() as kc:
        # Note: faulthandler.register is not available on windows.
        code = "\n".join(
            [
                "import sys",
                "import faulthandler",
                "import signal",
                "faulthandler.enable()",
                'if not sys.platform.startswith("win32"):',
                "    faulthandler.register(signal.SIGTERM)",
            ]
        )
        _, reply = execute(code, kc=kc)
        assert reply["status"] == "ok", reply.get("traceback", "")


def test_help_output():
    """ipython kernel --help-all works"""
    cmd = [sys.executable, "-m", "IPython", "kernel", "--help-all"]
    proc = subprocess.run(cmd, timeout=30, capture_output=True, check=True)
    assert proc.returncode == 0, proc.stderr
    assert b"Traceback" not in proc.stderr
    assert b"Options" in proc.stdout
    assert b"Class" in proc.stdout


def test_is_complete():
    with kernel() as kc:
        # There are more test cases for this in core - here we just check
        # that the kernel exposes the interface correctly.
        kc.is_complete("2+2")
        reply = kc.get_shell_msg(timeout=TIMEOUT)
        assert reply["content"]["status"] == "complete"

        # SyntaxError
        kc.is_complete("raise = 2")
        reply = kc.get_shell_msg(timeout=TIMEOUT)
        assert reply["content"]["status"] == "invalid"

        kc.is_complete("a = [1,\n2,")
        reply = kc.get_shell_msg(timeout=TIMEOUT)
        assert reply["content"]["status"] == "incomplete"
        assert reply["content"]["indent"] == ""

        # Cell magic ends on two blank lines for console UIs
        kc.is_complete("%%timeit\na\n\n")
        reply = kc.get_shell_msg(timeout=TIMEOUT)
        assert reply["content"]["status"] == "complete"


@pytest.mark.skipif(sys.platform != "win32", reason="only run on Windows")
def test_complete():
    with kernel() as kc:
        execute("a = 1", kc=kc)
        wait_for_idle(kc)
        cell = "import IPython\nb = a."
        kc.complete(cell)
        reply = kc.get_shell_msg(timeout=TIMEOUT)

    c = reply["content"]
    assert c["status"] == "ok"
    start = cell.find("a.")
    end = start + 2
    assert c["cursor_end"] == cell.find("a.") + 2
    assert c["cursor_start"] <= end

    # there are many right answers for cursor_start,
    # so verify application of the completion
    # rather than the value of cursor_start

    matches = c["matches"]
    assert matches
    for m in matches:
        completed = cell[: c["cursor_start"]] + m
        assert completed.startswith(cell)


def test_matplotlib_inline_on_import():
    pytest.importorskip("matplotlib", reason="this test requires matplotlib")
    with kernel() as kc:
        cell = "\n".join(
            ["import matplotlib, matplotlib.pyplot as plt", "backend = matplotlib.get_backend()"]
        )
        _, reply = execute(cell, user_expressions={"backend": "backend"}, kc=kc)
        _check_status(reply)
        backend_bundle = reply["user_expressions"]["backend"]
        _check_status(backend_bundle)
        assert "backend_inline" in backend_bundle["data"]["text/plain"]


def test_message_order():
    N = 100  # number of messages to test
    with kernel() as kc:
        _, reply = execute("a = 1", kc=kc)
        _check_status(reply)
        offset = reply["execution_count"] + 1
        cell = "a += 1\na"
        msg_ids = []
        # submit N executions as fast as we can
        for _ in range(N):
            msg_ids.append(kc.execute(cell))
        # check message-handling order
        for i, msg_id in enumerate(msg_ids, offset):
            reply = kc.get_shell_msg(timeout=TIMEOUT)
            _check_status(reply["content"])
            assert reply["content"]["execution_count"] == i
            assert reply["parent_header"]["msg_id"] == msg_id


@pytest.mark.skipif(
    sys.platform.startswith("linux") or sys.platform.startswith("darwin"),
    reason="test only on windows",
)
def test_unc_paths():
    with kernel() as kc, TemporaryDirectory() as td:
        drive_file_path = os.path.join(td, "unc.txt")
        with open(drive_file_path, "w+") as f:
            f.write("# UNC test")
        unc_root = "\\\\localhost\\C$"
        file_path = os.path.splitdrive(os.path.dirname(drive_file_path))[1]
        unc_file_path = os.path.join(unc_root, file_path[1:])

        kc.execute(f"cd {unc_file_path:s}")
        reply = kc.get_shell_msg(timeout=TIMEOUT)
        assert reply["content"]["status"] == "ok"
        out, _err = assemble_output(kc.get_iopub_msg)
        assert unc_file_path in out

        flush_channels(kc)
        kc.execute(code="ls")
        reply = kc.get_shell_msg(timeout=TIMEOUT)
        assert reply["content"]["status"] == "ok"
        out, _err = assemble_output(kc.get_iopub_msg)
        assert "unc.txt" in out

        kc.execute(code="cd")
        reply = kc.get_shell_msg(timeout=TIMEOUT)
        assert reply["content"]["status"] == "ok"


@pytest.mark.skipif(
    platform.python_implementation() == "PyPy",
    reason="does not work on PyPy",
)
def test_shutdown():
    """Kernel exits after polite shutdown_request"""
    with new_kernel() as kc:
        km = kc.parent
        execute("a = 1", kc=kc)
        wait_for_idle(kc)
        kc.shutdown()
        for _ in range(300):  # 30s timeout
            if km.is_alive():
                time.sleep(0.1)
            else:
                break
        assert not km.is_alive()


@pytest.mark.skipif(
    platform.python_implementation() == "PyPy",
    reason="does not work on PyPy",
)
@pytest.mark.skipif(
    os.name == "nt",
    reason="multiprocessing resource tracker is POSIX-only",
)
def test_shutdown_fast_with_multiprocessing_resource_tracker():
    """Graceful shutdown returns promptly after a kernel creates a multiprocessing primitive.

    Regression test for https://github.com/ipython/ipykernel/issues/1601.
    Creating a synchronization primitive under the ``forkserver`` or ``spawn``
    start method spawns a resource tracker child that ignores SIGTERM. Before
    the fix, the SIGTERM schedule in ``_progressively_terminate_all_children``
    would run to completion (~14s) before the shutdown could proceed, and a
    zombie tracker after SIGKILL would stall the SIGKILL schedule for another
    ~14s.
    """
    with new_kernel() as kc:
        km = kc.parent
        execute(
            "import multiprocessing; "
            "ctx = multiprocessing.get_context('forkserver'); "
            "lock = ctx.Lock()",
            kc=kc,
        )
        wait_for_idle(kc)
        km.shutdown_wait_time = 60
        t0 = time.monotonic()
        km.shutdown_kernel(now=False)
        # 10s cap is a generous ceiling; without the fix shutdown takes >=14s.
        assert time.monotonic() - t0 < 10


@pytest.mark.skipif(
    platform.python_implementation() == "PyPy",
    reason="does not work on PyPy",
)
@pytest.mark.skipif(
    os.name == "nt",
    reason="POSIX-only: zombie status is not reported on Windows",
)
def test_shutdown_fast_with_unreaped_child():
    """Graceful shutdown returns promptly when the kernel has an unreaped child.

    ``_process_children`` uses psutil's recursive ``children()``, which lists
    zombies alongside live processes. Nothing in :class:`Kernel` calls
    :func:`os.waitpid`, so a child that exited on its own without being
    waited for stays in the list after SIGTERM, keeping the loop running
    through its full schedule even though nothing is left to signal. The
    fix filters zombies out of the list.
    """
    with new_kernel() as kc:
        km = kc.parent
        execute(
            "import subprocess; p = subprocess.Popen(['true'])",
            kc=kc,
        )
        wait_for_idle(kc)
        # Let the subprocess exit so it becomes a zombie.
        time.sleep(0.5)
        km.shutdown_wait_time = 60
        t0 = time.monotonic()
        km.shutdown_kernel(now=False)
        assert time.monotonic() - t0 < 10


@pytest.mark.skipif(
    platform.python_implementation() == "PyPy",
    reason="does not work on PyPy",
)
@pytest.mark.skipif(
    os.name == "nt",
    reason="multiprocessing resource tracker is POSIX-only",
)
def test_shutdown_fast_with_multiprocessing_process_holding_tracker():
    """Graceful shutdown returns promptly when a child holds the tracker pipe.

    Multiprocessing children inherit a copy of the write end of the resource
    tracker's control pipe. The earlier version of the fix called
    ``_resource_tracker._stop()`` before signalling children, which closes
    the kernel's end of the pipe and then blocks in ``os.waitpid`` without a
    timeout; while any surviving child still holds a copy of the write end,
    the tracker never exits and the shutdown deadlocks. Skipping the tracker
    in ``_process_children`` instead sidesteps the deadlock and lets
    ``jupyter_client``'s ``shutdown_wait_time`` window apply as intended.
    """
    with new_kernel() as kc:
        km = kc.parent
        execute(
            "import multiprocessing, signal, time\n"
            "ctx = multiprocessing.get_context('fork')\n"
            "lock = multiprocessing.get_context('forkserver').Lock()\n"
            "def _work():\n"
            "    signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            "    time.sleep(600)\n"
            "p = ctx.Process(target=_work)\n"
            "p.start()",
            kc=kc,
        )
        wait_for_idle(kc)
        km.shutdown_wait_time = 60
        t0 = time.monotonic()
        km.shutdown_kernel(now=False)
        # Without the fix (either the old _stop() approach or the pre-fix
        # main) this stays blocked past 14s / past 60s.
        assert time.monotonic() - t0 < 15


def test_interrupt_during_input():
    """
    The kernel exits after being interrupted while waiting in input().

    input() appears to have issues other functions don't, and it needs to be
    interruptible in order for pdb to be interruptible.
    """
    with new_kernel() as kc:
        km = kc.parent
        msg_id = kc.execute("input()")
        time.sleep(1)  # Make sure it's actually waiting for input.
        km.interrupt_kernel()
        from .test_message_spec import validate_message

        # If we failed to interrupt interrupt, this will timeout:
        reply = get_reply(kc, msg_id, TIMEOUT)
        validate_message(reply, "execute_reply", msg_id)


@pytest.mark.skipif(os.name == "nt", reason="Message based interrupt not supported on Windows")
def test_interrupt_with_message():
    with new_kernel() as kc:
        km = kc.parent
        km.kernel_spec.interrupt_mode = "message"
        msg_id = kc.execute("input()")
        time.sleep(1)  # Make sure it's actually waiting for input.
        km.interrupt_kernel()
        from .test_message_spec import validate_message

        # If we failed to interrupt interrupt, this will timeout:
        reply = get_reply(kc, msg_id, TIMEOUT)
        validate_message(reply, "execute_reply", msg_id)


@pytest.mark.skipif(
    "__pypy__" in sys.builtin_module_names,
    reason="fails on pypy",
)
def test_interrupt_during_pdb_set_trace():
    """
    The kernel exits after being interrupted while waiting in pdb.set_trace().

    Merely testing input() isn't enough, pdb has its own issues that need
    to be handled in addition.

    This test will fail with versions of IPython < 7.14.0.
    """
    with new_kernel() as kc:
        km = kc.parent
        msg_id = kc.execute("import pdb; pdb.set_trace()")
        msg_id2 = kc.execute("3 + 4")
        time.sleep(1)  # Make sure it's actually waiting for input.
        km.interrupt_kernel()
        from .test_message_spec import validate_message

        # If we failed to interrupt interrupt, this will timeout:
        reply = get_reply(kc, msg_id, TIMEOUT)
        validate_message(reply, "execute_reply", msg_id)
        # If we failed to interrupt interrupt, this will timeout:
        reply = get_reply(kc, msg_id2, TIMEOUT)
        validate_message(reply, "execute_reply", msg_id2)


def test_control_thread_priority():
    N = 5
    with new_kernel() as kc:
        msg_id = kc.execute("pass")
        get_reply(kc, msg_id)

        sleep_msg_id = kc.execute("import asyncio; await asyncio.sleep(2)")

        # submit N shell messages
        shell_msg_ids = []
        for i in range(N):
            shell_msg_ids.append(kc.execute(f"i = {i}"))

        # ensure all shell messages have arrived at the kernel before any control messages
        time.sleep(0.5)
        # at this point, shell messages should be waiting in msg_queue,
        # rather than zmq while the kernel is still in the middle of processing
        # the first execution

        # now send N control messages
        control_msg_ids = []
        for _ in range(N):
            msg = kc.session.msg("kernel_info_request", {})
            kc.control_channel.send(msg)
            control_msg_ids.append(msg["header"]["msg_id"])

        # finally, collect the replies on both channels for comparison
        get_reply(kc, sleep_msg_id)
        shell_replies = []
        for msg_id in shell_msg_ids:
            shell_replies.append(get_reply(kc, msg_id))

        control_replies = []
        for msg_id in control_msg_ids:
            control_replies.append(get_reply(kc, msg_id, channel="control"))

    # verify that all control messages were handled before all shell messages
    shell_dates = [msg["header"]["date"] for msg in shell_replies]
    control_dates = [msg["header"]["date"] for msg in control_replies]
    # comparing first to last ought to be enough, since queues preserve order
    # use <= in case of very-fast handling and/or low resolution timers
    assert control_dates[-1] <= shell_dates[0]


def test_sequential_control_messages():
    with new_kernel() as kc:
        msg_id = kc.execute("import time")
        get_reply(kc, msg_id)

        # Send multiple messages on the control channel.
        # Using execute messages to vary duration.
        sleeps = [0.6, 0.3, 0.1]

        # Prepare messages
        msgs = [
            kc.session.msg("execute_request", {"code": f"time.sleep({sleep})"}) for sleep in sleeps
        ]
        msg_ids = [msg["header"]["msg_id"] for msg in msgs]

        # Submit messages
        for msg in msgs:
            kc.control_channel.send(msg)

        # Get replies
        replies = [get_reply(kc, msg_id, channel="control") for msg_id in msg_ids]

        def ensure_datetime(arg):
            # Support arg which is a datetime or str.
            if isinstance(arg, str):
                if sys.version_info[:2] < (3, 11) and arg.endswith("Z"):
                    # Python < 3.11 doesn't support "Z" suffix in datetime.fromisoformat,
                    # so use alternative timezone format.
                    # https://github.com/python/cpython/issues/80010
                    arg = arg[:-1] + "+00:00"
                return datetime.fromisoformat(arg)
            return arg

        # Check messages are processed in order, one at a time, and of a sensible duration.
        previous_end = None
        for reply, sleep in zip(replies, sleeps, strict=False):
            start = ensure_datetime(reply["metadata"]["started"])
            end = ensure_datetime(reply["header"]["date"])

            if previous_end is not None:
                assert start >= previous_end
            previous_end = end

            assert end >= start + timedelta(seconds=sleep)


def _child():
    print("in child", os.getpid())

    def _print_and_exit(sig, frame):
        print(f"Received signal {sig}")
        # take some time so retries are triggered
        time.sleep(0.5)
        sys.exit(-sig)

    signal.signal(signal.SIGTERM, _print_and_exit)
    time.sleep(30)


def _start_children():
    ip = IPython.get_ipython()  # type:ignore[attr-defined]
    ns = ip.user_ns

    cmd = [sys.executable, "-c", f"from {__name__} import _child; _child()"]
    child_pg = Popen(cmd, start_new_session=False)
    child_newpg = Popen(cmd, start_new_session=True)
    ns["pid"] = os.getpid()
    ns["child_pg"] = child_pg.pid
    ns["child_newpg"] = child_newpg.pid
    # give them time to start up and register signal handlers
    time.sleep(1)


@pytest.mark.skipif(
    platform.python_implementation() == "PyPy",
    reason="does not work on PyPy",
)
@pytest.mark.skipif(
    sys.platform.lower() == "linux",
    reason="Stalls on linux",
)
def test_shutdown_subprocesses():
    """Kernel exits after polite shutdown_request"""
    with new_kernel() as kc:
        km = kc.parent
        _msg_id, reply = execute(
            f"from {__name__} import _start_children\n_start_children()",
            kc=kc,
            user_expressions={
                "pid": "pid",
                "child_pg": "child_pg",
                "child_newpg": "child_newpg",
            },
        )
        print(reply)
        expressions = reply["user_expressions"]
        kernel_process = psutil.Process(int(expressions["pid"]["data"]["text/plain"]))
        child_pg = psutil.Process(int(expressions["child_pg"]["data"]["text/plain"]))
        child_newpg = psutil.Process(int(expressions["child_newpg"]["data"]["text/plain"]))
        wait_for_idle(kc)

        kc.shutdown()
        for _ in range(300):  # 30s timeout
            if km.is_alive():
                time.sleep(0.1)
            else:
                break
        assert not km.is_alive()
        assert not kernel_process.is_running()
        # child in the process group shut down
        assert not child_pg.is_running()
        # child outside the process group was not shut down (unix only)
        if os.name != "nt":
            assert child_newpg.is_running()
        try:
            child_newpg.terminate()
        except psutil.NoSuchProcess:
            pass


def test_parent_header_and_ident():
    # Kernel._parent_ident is private but kept for backward compatibility,
    # see https://github.com/jupyterlab/jupyterlab/issues/17785
    with kernel() as kc:
        # get_parent('shell')
        msg_id, _ = execute(
            kc=kc,
            code="k=get_ipython().kernel; p=k.get_parent('shell'); print(p['header']['msg_id'], p['header']['session'])",
        )
        stdout, _ = assemble_output(kc.get_iopub_msg, parent_msg_id=msg_id)
        check_msg_id, session = stdout.split()
        assert check_msg_id == msg_id
        assert check_msg_id.startswith(msg_id)

        # _parent_ident['shell']
        msg_id, _ = execute(kc=kc, code="print(k._parent_ident['shell'])")
        stdout, _ = assemble_output(kc.get_iopub_msg, parent_msg_id=msg_id)
        assert stdout == f"[b'{session}']\n"

        # Send a control message
        msg = kc.session.msg("kernel_info_request")
        kc.control_channel.send(msg)
        control_msg_id = msg["header"]["msg_id"]
        assemble_output(kc.get_iopub_msg, parent_msg_id=control_msg_id)

        # get_parent('control')
        msg_id, _ = execute(
            kc=kc,
            code="p=k.get_parent('control'); print(p['header']['msg_id'], p['header']['session'])",
        )
        stdout, _ = assemble_output(kc.get_iopub_msg, parent_msg_id=msg_id)
        check_msg_id, session = stdout.split()
        assert check_msg_id == control_msg_id
        assert check_msg_id.startswith(control_msg_id)

        # _parent_ident['control']
        msg_id, _ = execute(kc=kc, code="print(k._parent_ident['control'])")
        stdout, _ = assemble_output(kc.get_iopub_msg, parent_msg_id=msg_id)
        assert stdout == f"[b'{session}']\n"


def test_context_vars():
    with new_kernel() as kc:
        msg_id, _ = execute(
            kc=kc,
            code="from contextvars import ContextVar, copy_context\nctxvar = ContextVar('var', default='default')",
        )
        stdout, _ = assemble_output(kc.get_iopub_msg, parent_msg_id=msg_id)

        msg_id, _ = execute(
            kc=kc,
            code="print(ctxvar.get())",
        )
        stdout, _ = assemble_output(kc.get_iopub_msg, parent_msg_id=msg_id)
        assert stdout.strip() == "default"

        msg_id, _ = execute(
            kc=kc,
            code="ctxvar.set('set'); print(ctxvar.get())",
        )
        stdout, _ = assemble_output(kc.get_iopub_msg, parent_msg_id=msg_id)
        assert stdout.strip() == "set"

        msg_id, _ = execute(
            kc=kc,
            code="print(ctxvar.get())",
        )
        stdout, _ = assemble_output(kc.get_iopub_msg, parent_msg_id=msg_id)
        assert stdout.strip() == "set"
