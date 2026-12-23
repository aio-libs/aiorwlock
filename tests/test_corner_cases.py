import asyncio
import contextlib
from collections import deque

import pytest

from aiorwlock import RWLock

ensure_future = asyncio.ensure_future


@contextlib.contextmanager
def should_fail(timeout, loop):
    task = asyncio.current_task(loop)

    handle = loop.call_later(timeout, task.cancel)
    try:
        yield
    except asyncio.CancelledError:
        handle.cancel()
        return
    else:
        msg = f'Inner task expected to be cancelled: {task}'
        pytest.fail(msg)


@pytest.mark.asyncio
async def test_get_write_then_read(loop):
    rwlock = RWLock()

    rl = rwlock.reader
    wl = rwlock.writer
    async with wl:
        assert wl.locked
        assert not rl.locked

        async with rl:
            assert wl.locked
            assert rl.locked


@pytest.mark.asyncio
async def test_get_write_then_read_and_write_again(loop):
    rwlock = RWLock()
    rl = rwlock.reader
    wl = rwlock.writer

    f = loop.create_future()
    writes = []

    async def get_write_lock():
        await f
        with should_fail(0.1, loop):
            async with wl:
                assert wl.locked
                writes.append('should not be here')

    ensure_future(get_write_lock())

    async with wl:
        assert wl.locked

        async with rl:
            f.set_result(None)
            await asyncio.sleep(0.12)
            # second task can not append to writes
            assert writes == []
            assert rl.locked


@pytest.mark.asyncio
async def test_writers_deadlock(loop):
    rwlock = RWLock()
    rl = rwlock.reader
    wl = rwlock.writer

    # Scenario:
    # - task A (this) acquires read lock
    # - task B,C wait for write lock
    #
    # A releases the lock and, in the same loop interation,
    # task B gets cancelled (eg: by timeout);
    # B gets cancelled without waking up next waiter -- deadlock;
    #
    # See asyncio.Lock deadlock issue:
    #   https://github.com/python/cpython/pull/1031

    async def coro():
        async with wl:
            assert wl.locked
            await asyncio.sleep(0.2, loop)

    async with rl:
        assert rl.locked
        task_b = ensure_future(coro())
        task_c = ensure_future(coro())
        await asyncio.sleep(0.1, loop)
    # cancel lock waiter right after release
    task_b.cancel()
    assert not rl.locked

    # wait task_c to complete
    await asyncio.sleep(0.3, loop)
    assert task_c.done()
    assert not rl.locked
    assert not wl.locked


@pytest.mark.asyncio
async def test_readers_cancel(loop):
    rwlock = RWLock()
    rl = rwlock.reader
    wl = rwlock.writer

    async def coro(lock):
        async with lock:
            assert lock.locked
            await asyncio.sleep(0.2, loop)

    async with wl:
        assert wl.locked
        task_b = ensure_future(coro(rl))
        task_c = ensure_future(coro(rl))
        await asyncio.sleep(0.1, loop)

    task_b.cancel()
    assert not wl.locked

    await task_c
    assert task_c.done()
    assert not rl.locked
    assert not wl.locked


@pytest.mark.asyncio
async def test_canceled_inside_acquire(loop):
    rwlock = RWLock()
    rl = rwlock.reader

    async def coro(lock):
        async with lock:
            pass

    task = ensure_future(coro(rl))
    await asyncio.sleep(0)
    task.cancel()

    try:
        await task
    except asyncio.CancelledError:
        pass

    assert not rl.locked


@pytest.mark.asyncio
async def test_race_multiple_writers(loop):
    seq = []

    async def write_wait(lock):
        async with lock.reader:
            await asyncio.sleep(0.1)
            seq.append('READ')
        async with lock.writer:
            seq.append('START1')
            await asyncio.sleep(0.1)
            seq.append('FIN1')

    async def write(lock):
        async with lock.writer:
            seq.append('START2')
            await asyncio.sleep(0.1)
            seq.append('FIN2')

    lock = RWLock(fast=True)
    await asyncio.gather(write_wait(lock), write(lock))
    assert seq == ['READ', 'START2', 'FIN2', 'START1', 'FIN1']


@pytest.mark.asyncio
async def test_cancelled_reader_waiters() -> None:
    rwlock = RWLock()
    rl = rwlock.reader
    wl = rwlock.writer
    acquired = False

    # Scenario:
    # - task A (this) acquires write lock
    # - tasks B, C wait for read lock
    #
    # C gets cancelled while waiting for A to release the lock
    # B should proceed without deadlock

    async def read_task() -> None:
        nonlocal acquired
        async with rl:
            acquired = True

    async with wl:
        assert wl.locked
        # Create reader tasks that will wait
        task_b = ensure_future(read_task())
        task_c = ensure_future(read_task())
        await asyncio.sleep(0.1)
        # Cancel one of the waiting readers
        task_c.cancel()
        await asyncio.sleep(0.1)

    with pytest.raises(asyncio.CancelledError):
        await task_c

    # Task B should complete without deadlock
    await asyncio.wait_for(task_b, timeout=1.0)
    assert acquired
    assert not rl.locked
    assert not wl.locked


@pytest.mark.asyncio
async def test_cancelled_writer_waiters() -> None:
    rwlock = RWLock()
    rl = rwlock.reader
    wl = rwlock.writer
    acquired = False

    # Scenario:
    # - task A (this) acquires read lock
    # - tasks B, C wait for write lock
    #
    # C gets cancelled while waiting for A to release the lock
    # B should proceed without deadlock

    async def write_task() -> None:
        nonlocal acquired
        async with wl:
            acquired = True

    async with rl:
        assert rl.locked
        # Create writer tasks that will wait
        task_b = ensure_future(write_task())
        task_c = ensure_future(write_task())
        await asyncio.sleep(0.1)
        # Cancel one waiting writer
        task_c.cancel()
        await asyncio.sleep(0.1)

    with pytest.raises(asyncio.CancelledError):
        await task_c

    # Task B should complete without deadlock
    await asyncio.wait_for(task_b, timeout=1.0)
    assert acquired
    assert not rl.locked
    assert not wl.locked


@pytest.mark.asyncio
@pytest.mark.parametrize('fast', [True, False])
async def test_cancelled_writer_wakes_readers_behind_it(fast) -> None:
    rwlock = RWLock(fast=fast)

    async def write() -> None:
        async with rwlock.writer_lock:
            pass

    async def read() -> None:
        async with rwlock.reader_lock:
            pass

    async with rwlock.reader_lock:
        writer = asyncio.create_task(write())
        await asyncio.sleep(0)
        reader = asyncio.create_task(read())
        await asyncio.sleep(0)
        assert not reader.done()

        writer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await writer

        # Only readers are left, so the first one must not block the second.
        await asyncio.wait_for(reader, 1)


@pytest.mark.asyncio
async def test_reader_batch_is_scanned_once(fast_track) -> None:
    class CountingDeque(deque):
        visits = 0

        def __iter__(self):
            for fut in super().__iter__():
                self.visits += 1
                yield fut

    rwlock = RWLock(fast=fast_track)
    waiters = CountingDeque()
    rwlock.reader_lock._lock._read_waiters = waiters

    async def read() -> None:
        async with rwlock.reader_lock:
            pass

    async with rwlock.writer_lock:
        readers = [asyncio.create_task(read()) for _ in range(100)]
        await asyncio.sleep(0)
        queued = len(waiters)

    await asyncio.wait_for(asyncio.gather(*readers), 2)
    assert queued == len(readers)
    # Releasing each reader must not rescan the rest of the woken batch.
    assert waiters.visits <= queued
