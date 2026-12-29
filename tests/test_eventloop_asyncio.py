"""Unit tests for asyncio eventloop exit hook."""

import asyncio
from unittest.mock import AsyncMock

from ipykernel.eventloops import _background_tasks, loop_asyncio_exit


def test_loop_asyncio_exit_not_running(monkeypatch):
    loop = asyncio.new_event_loop()
    finalized: list[bool] = []
    try:
        monkeypatch.setattr(asyncio, "get_event_loop", lambda: loop)

        async def sample_agen():
            try:
                yield 1
            finally:
                finalized.append(True)

        agen = sample_agen()

        async def start_agen():
            assert await agen.__anext__() == 1

        loop.run_until_complete(start_agen())
        orig_shutdown = loop.shutdown_asyncgens
        spy = AsyncMock(side_effect=orig_shutdown)
        monkeypatch.setattr(loop, "shutdown_asyncgens", spy)

        loop_asyncio_exit(None)

        spy.assert_awaited_once()
        assert finalized == [True]
        assert getattr(loop, "_should_close", False) is True
        assert loop.is_closed()
    finally:
        if not loop.is_closed():
            loop.close()


def test_loop_asyncio_exit_running(monkeypatch):
    loop = asyncio.new_event_loop()
    finalized: list[bool] = []
    guard_fired = False
    try:
        monkeypatch.setattr(asyncio, "get_event_loop", lambda: loop)

        async def sample_agen():
            try:
                yield 1
            finally:
                finalized.append(True)

        agen = sample_agen()

        async def start_agen():
            assert await agen.__anext__() == 1

        loop.run_until_complete(start_agen())
        orig_shutdown = loop.shutdown_asyncgens
        spy = AsyncMock(side_effect=orig_shutdown)
        monkeypatch.setattr(loop, "shutdown_asyncgens", spy)

        def on_guard():
            nonlocal guard_fired
            guard_fired = True
            loop.stop()

        loop.call_soon(loop_asyncio_exit, None)
        guard = loop.call_later(2.0, on_guard)
        try:
            loop.run_forever()
        finally:
            guard.cancel()

        assert not guard_fired
        spy.assert_awaited_once()
        assert finalized == [True]
        assert getattr(loop, "_should_close", False) is True
        assert len(_background_tasks) == 0
    finally:
        if not loop.is_closed():
            loop.close()


def test_loop_asyncio_exit_running_idempotent(monkeypatch):
    loop = asyncio.new_event_loop()
    guard_fired = False
    try:
        monkeypatch.setattr(asyncio, "get_event_loop", lambda: loop)
        orig_shutdown = loop.shutdown_asyncgens
        spy = AsyncMock(side_effect=orig_shutdown)
        monkeypatch.setattr(loop, "shutdown_asyncgens", spy)

        def on_guard():
            nonlocal guard_fired
            guard_fired = True
            loop.stop()

        def call_exit_twice():
            loop_asyncio_exit(None)
            loop_asyncio_exit(None)

        loop.call_soon(call_exit_twice)
        guard = loop.call_later(2.0, on_guard)
        try:
            loop.run_forever()
        finally:
            guard.cancel()

        assert not guard_fired
        spy.assert_awaited_once()
        assert getattr(loop, "_should_close", False) is True
        assert len(_background_tasks) == 0
    finally:
        if not loop.is_closed():
            loop.close()


def test_loop_asyncio_exit_already_closed(monkeypatch):
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(asyncio, "get_event_loop", lambda: loop)
    loop.close()
    loop_asyncio_exit(None)
    assert loop.is_closed()


def test_loop_asyncio_exit_no_current_loop(monkeypatch):
    def raise_no_loop():
        msg = "There is no current event loop in thread"
        raise RuntimeError(msg)

    monkeypatch.setattr(asyncio, "get_event_loop", raise_no_loop)
    loop_asyncio_exit(None)
