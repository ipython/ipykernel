"""Test async/await integration"""

import sys

import pytest

from .test_message_spec import validate_message
from .utils import (
    TIMEOUT,
    assemble_output,
    execute,
    flush_channels,
    get_reply,
    start_new_kernel,
    wait_for_stream,
)

KC = KM = None


@pytest.fixture(autouse=True)
def _setup_env():
    """start the global kernel (if it isn't running) and return its client"""
    global KM, KC
    KM, KC = start_new_kernel()
    flush_channels(KC)
    yield
    assert KC is not None
    assert KM is not None
    KC.stop_channels()
    KM.shutdown_kernel(now=True)


def test_async_await():
    flush_channels(KC)
    _msg_id, content = execute("import asyncio; await asyncio.sleep(0.1)", KC)
    assert content["status"] == "ok", content


@pytest.mark.parametrize("asynclib", ["asyncio", "trio"])
def test_async_interrupt(asynclib, request):
    assert KC is not None
    assert KM is not None
    try:
        __import__(asynclib)
    except ImportError:
        pytest.skip("Requires %s" % asynclib)
    request.addfinalizer(lambda: execute("%autoawait " + asynclib, KC))

    flush_channels(KC)
    msg_id, content = execute("%autoawait " + asynclib, KC)
    assert content["status"] == "ok", content

    flush_channels(KC)
    msg_id = KC.execute(f"print('begin'); import {asynclib}; await {asynclib}.sleep(5)")
    busy = KC.get_iopub_msg(timeout=TIMEOUT)
    validate_message(busy, "status", msg_id)
    assert busy["content"]["execution_state"] == "busy"
    echo = KC.get_iopub_msg(timeout=TIMEOUT)
    validate_message(echo, "execute_input")
    stream = KC.get_iopub_msg(timeout=TIMEOUT)
    # wait for the stream output to be sure kernel is in the async block
    validate_message(stream, "stream")
    assert stream["content"]["text"] == "begin\n"

    KM.interrupt_kernel()
    reply = KC.get_shell_msg()["content"]
    assert reply["status"] == "error", reply
    assert reply["ename"] in {"CancelledError", "KeyboardInterrupt"}

    flush_channels(KC)


def test_blocking_code_in_an_async_cell_is_interrupted():
    assert KC is not None
    assert KM is not None
    code = """
import time

async def block():
    print("started")
    time.sleep(3)

await block()
"""
    msg_id = KC.execute(code)
    assert wait_for_stream(KC, "stdout") == "started\n"
    KM.interrupt_kernel()
    reply = get_reply(KC, msg_id, TIMEOUT)
    assert reply["content"]["status"] == "error"
    assert reply["content"]["ename"] == "KeyboardInterrupt"
    if sys.version_info >= (3, 12):
        # the kernel cuts its signal handler from the traceback with sys.monitoring
        assert "ipykernel" not in "".join(reply["content"]["traceback"])


def test_blocking_tasks_of_an_async_cell_are_interrupted():
    assert KC is not None
    assert KM is not None
    code = """
import asyncio
import time

async def block(i):
    time.sleep(0.5)
    print(i)

print("started")
await asyncio.gather(*[asyncio.create_task(block(i)) for i in range(6)])
"""
    msg_id = KC.execute(code)
    assert wait_for_stream(KC, "stdout") == "started\n"
    KM.interrupt_kernel()
    stdout, _ = assemble_output(
        KC.get_iopub_msg, timeout=TIMEOUT, parent_msg_id=msg_id, raise_error=False
    )
    reply = get_reply(KC, msg_id, TIMEOUT)
    assert reply["content"]["ename"] == "CancelledError"
    assert "5" not in stdout
