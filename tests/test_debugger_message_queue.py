"""Unit tests for the DAP framing in DebugpyMessageQueue."""

import json
import logging

from ipykernel.debugger import DebugpyMessageQueue


def dap_frame(message, extra_headers=b""):
    body = json.dumps(message, ensure_ascii=False).encode("utf-8")
    header = b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
    return header + extra_headers + b"\r\n" + body


def make_queue():
    events = []
    queue = DebugpyMessageQueue(events.append, logging.getLogger(__name__))
    return queue, events


def drain(queue):
    messages = []
    while not queue.message_queue.empty():
        messages.append(queue.message_queue.get_nowait())
    return messages


NON_ASCII = {
    "seq": 1,
    "type": "response",
    "command": "variables",
    "body": {"variables": [{"name": "x", "value": "日本語の値です"}]},
}
ASCII = {"seq": 2, "type": "response", "command": "threads", "body": {"threads": []}}


def test_non_ascii_message_does_not_misalign_following_message():
    # Content-Length counts bytes; the body above is longer in bytes than
    # in characters, which used to consume the start of the next frame.
    queue, _events = make_queue()
    queue.put_tcp_frame(dap_frame(NON_ASCII) + dap_frame(ASCII))
    assert drain(queue) == [NON_ASCII, ASCII]
    assert queue.tcp_buffer == b""


def test_frame_split_at_any_byte():
    queue, _events = make_queue()
    wire = dap_frame(NON_ASCII) + dap_frame(ASCII)
    for index in range(len(wire)):
        queue.put_tcp_frame(wire[index : index + 1])
    assert drain(queue) == [NON_ASCII, ASCII]


def test_event_callback_and_extra_header():
    queue, events = make_queue()
    event = {"seq": 3, "type": "event", "event": "stopped", "body": {"reason": "停止"}}
    queue.put_tcp_frame(
        dap_frame(
            event, extra_headers=b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
        )
    )
    assert events == [event]
    assert drain(queue) == []


def test_malformed_content_length_does_not_wedge_queue():
    queue, _events = make_queue()
    queue.put_tcp_frame(b"Content-Length: nope\r\n\r\n{}" + dap_frame(ASCII))
    queue.put_tcp_frame(b"Content-Length: -1\r\n\r\n{}" + dap_frame(NON_ASCII))
    assert drain(queue) == [ASCII, NON_ASCII]


def test_undecodable_message_does_not_wedge_queue():
    queue, _events = make_queue()
    queue.put_tcp_frame(b"Content-Length: 5\r\n\r\nxxxxx" + dap_frame(ASCII))
    assert drain(queue) == [ASCII]
