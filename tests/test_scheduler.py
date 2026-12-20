import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone

import pytest

from assistantd.scheduler import DueHandler, Scheduler

T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)


class Handler:
    def __init__(self, due=None): self.due, self.fired = due, []
    def next_due(self): return self.due
    async def fire_due(self, now):
        self.fired.append(now)
        if self.due and self.due <= now: self.due = None


# --- tests from the plan ---------------------------------------------------


async def test_tick_fires_due_and_returns_delay():
    h = Handler(T0 + timedelta(seconds=30))
    s = Scheduler([h], now=lambda: T0)
    assert await s.tick(T0) == 30.0 and h.fired == []
    h.due = T0 - timedelta(seconds=1)
    assert await s.tick(T0) == None and h.fired == [T0]


async def test_tick_returns_none_without_deadlines():
    s = Scheduler([Handler()], now=lambda: T0)
    assert await s.tick(T0) is None


async def test_handler_exception_does_not_stop_other_handlers():
    class Bad(Handler):
        async def fire_due(self, now): raise RuntimeError("boom")
    good = Handler(T0)
    s = Scheduler([Bad(T0), good], now=lambda: T0)
    assert await s.tick(T0) is None
    assert good.fired == [T0]


async def test_run_fires_when_woken_and_detects_clock_jump():
    now = {"t": T0}
    h = Handler()
    s = Scheduler([h], now=lambda: now["t"], max_sleep_seconds=0.01)
    task = asyncio.create_task(s.run())
    await asyncio.sleep(0.02)
    h.due = now["t"] + timedelta(seconds=120)   # far in the future
    s.wake()
    await asyncio.sleep(0.02)
    now["t"] = h.due + timedelta(seconds=1)      # wall clock jumps forward
    for _ in range(50):
        if h.fired: break
        await asyncio.sleep(0.01)
    s.stop(); await asyncio.wait_for(task, 1.0)
    assert h.fired == [now["t"]]


# --- tick ------------------------------------------------------------------


async def test_tick_fires_exactly_at_the_deadline_and_passes_the_current_time():
    h = Handler(T0)
    assert await Scheduler([h]).tick(T0) is None      # fired; nothing is left to wait for
    assert h.fired == [T0]


async def test_tick_uses_the_injected_clock_when_no_time_is_given():
    h = Handler(T0 + 30 * timedelta(seconds=1))
    s = Scheduler([h], now=lambda: T0)
    assert await s.tick() == 30.0 and h.fired == []
    assert await s.tick(T0 + MINUTE) is None and h.fired == [T0 + MINUTE]


async def test_tick_returns_the_earliest_deadline_across_handlers():
    later, sooner = Handler(T0 + 5 * MINUTE), Handler(T0 + MINUTE)
    assert await Scheduler([later, sooner]).tick(T0) == 60.0
    assert await Scheduler([sooner, later]).tick(T0) == 60.0     # order of handlers does not matter
    # An overdue handler fires and is done; the wait then targets the handler still pending.
    s = Scheduler([Handler(T0 + 2 * MINUTE), Handler(T0 - MINUTE)])
    assert await s.tick(T0) == 120.0
    s.stop()


async def test_a_deadline_left_in_the_past_by_its_handler_reports_zero():
    class Stuck(Handler):
        async def fire_due(self, now): self.fired.append(now)   # never clears its deadline
    s = Scheduler([Stuck(T0 - MINUTE)])
    assert await s.tick(T0) == 0.0
    s.stop()


async def test_handlers_are_served_in_the_given_order():
    order = []
    class Recorder(Handler):
        async def fire_due(self, now):
            order.append(id(self))
    a, b, c = Recorder(T0), Recorder(T0), Recorder(T0)
    await Scheduler([a, b, c]).tick(T0)
    assert order == [id(a), id(b), id(c)]


async def test_a_handler_that_cannot_report_its_deadline_is_skipped(caplog):
    class Broken(Handler):
        def next_due(self): raise RuntimeError("database is closed")
    good = Handler(T0 + MINUTE)
    s = Scheduler([Broken(), good])
    with caplog.at_level(logging.ERROR, logger="assistantd.scheduler"):
        assert await s.tick(T0) == 60.0
    assert good.fired == [] and "Broken" in caplog.text
    s.stop()


async def test_a_handler_that_cannot_report_its_deadline_is_asked_again_later():
    class Broken(Handler):
        asked = 0
        def next_due(self):
            type(self).asked += 1
            raise RuntimeError("database is closed")
    s = Scheduler([Broken()], now=lambda: T0, max_sleep_seconds=0.02)
    task = asyncio.create_task(s.run())
    try:
        await asyncio.sleep(0.15)
        assert Broken.asked >= 3
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)


async def test_a_failing_handler_is_reported_and_the_rest_of_the_tick_continues(caplog):
    class Bad(Handler):
        async def fire_due(self, now): raise RuntimeError("boom")
    before, after = Handler(T0), Handler(T0)
    with caplog.at_level(logging.ERROR, logger="assistantd.scheduler"):
        assert await Scheduler([before, Bad(T0), after]).tick(T0) is None
    assert before.fired == [T0] and after.fired == [T0]
    assert "boom" in caplog.text


async def test_due_handler_protocol_matches_the_handler_shape():
    assert isinstance(Handler(), DueHandler)
    assert not isinstance(object(), DueHandler)


# --- run loop --------------------------------------------------------------


async def test_a_scheduler_stopped_before_it_runs_fires_nothing():
    h = Handler(T0)                                  # overdue by the real clock
    s = Scheduler([h])
    s.stop()
    await asyncio.wait_for(s.run(), 1.0)
    assert h.fired == []


async def test_stop_ends_a_running_loop_and_wakes_it_from_a_deadline_less_wait():
    h = Handler(T0 + timedelta(hours=1))
    s = Scheduler([h], now=lambda: T0, max_sleep_seconds=60.0)
    task = asyncio.create_task(s.run())
    await asyncio.sleep(0.01)
    assert not task.done() and h.fired == []
    s.stop()
    await asyncio.wait_for(task, 1.0)
    assert h.fired == []


async def test_wake_makes_the_loop_look_again_without_a_deadline():
    h = Handler()
    s = Scheduler([h], now=lambda: T0, max_sleep_seconds=3600.0)
    task = asyncio.create_task(s.run())
    try:
        await asyncio.sleep(0.02)
        h.due = T0
        s.wake()
        for _ in range(100):
            if h.fired: break
            await asyncio.sleep(0.01)
        assert h.fired == [T0]
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)


async def test_a_wake_raised_during_a_tick_is_not_lost():
    class SelfWaking(Handler):
        async def fire_due(self, now):
            self.fired.append(now)
            self.due = now + timedelta(hours=1)   # far ahead: only the wake can bring the next tick
            s.wake()                              # raised while the tick is still running
    h = SelfWaking(T0)
    s = Scheduler([h], now=lambda: T0, max_sleep_seconds=3600.0)
    ticks = []
    tick = s.tick
    async def counting_tick(now=None):
        ticks.append(1)
        return await tick(now)
    s.tick = counting_tick
    task = asyncio.create_task(s.run())
    try:
        for _ in range(100):
            if len(ticks) >= 2: break
            await asyncio.sleep(0.01)
        assert len(ticks) >= 2 and h.fired == [T0]
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)


async def test_the_loop_keeps_serving_after_a_handler_crashes():
    class Bad(Handler):
        async def fire_due(self, now): raise RuntimeError("boom")
    bad, good = Bad(T0), Handler()
    s = Scheduler([bad, good], now=lambda: T0, max_sleep_seconds=0.01)
    task = asyncio.create_task(s.run())
    try:
        await asyncio.sleep(0.05)
        good.due = T0
        for _ in range(100):
            if good.fired: break
            await asyncio.sleep(0.01)
        assert not task.done() and good.fired == [T0]
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)


async def test_a_stuck_deadline_does_not_turn_into_a_busy_loop():
    class Stuck(Handler):
        async def fire_due(self, now): self.fired.append(now)
    h = Stuck(T0 - timedelta(hours=1))
    s = Scheduler([h], now=lambda: T0, max_sleep_seconds=0.01)
    task = asyncio.create_task(s.run())
    try:
        await asyncio.sleep(0.1)
        assert 1 <= len(h.fired) <= 30       # ~10 per 0.1 s, not thousands
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)


async def test_a_stuck_handler_that_wakes_on_every_attempt_cannot_starve_the_loop():
    # asyncio.wait_for() returns from an already set event at once, without a single turn
    # to the event loop: such a handler would freeze everything else running on it.
    starved = threading.Event()
    watchdog = threading.Timer(2.0, starved.set)

    class LoopStarved(BaseException):       # not an Exception: the scheduler must not swallow it
        pass

    class Stuck(Handler):
        async def fire_due(self, now):
            self.fired.append(now)
            if starved.is_set():
                raise LoopStarved("the loop gave no time to other tasks for 2 s")
            s.wake()

    h = Stuck(T0 - timedelta(hours=1))
    s = Scheduler([h], now=lambda: T0, max_sleep_seconds=0.02)

    async def heartbeat():
        for _ in range(10):
            await asyncio.sleep(0.01)

    watchdog.daemon = True
    watchdog.start()
    task = asyncio.create_task(s.run())
    try:
        await asyncio.create_task(heartbeat())   # 0.1 s during which the loop must keep serving
        assert len(h.fired) <= 30                # about ten attempts, not a spin
    finally:
        watchdog.cancel()
        s.stop()
        outcome = await asyncio.gather(task, return_exceptions=True)
    assert outcome == [None]


async def test_a_wake_raised_during_a_tick_reaches_the_handlers_served_before_it():
    class Enqueuer(Handler):
        def __init__(self, earlier):
            super().__init__(T0)
            self.earlier = earlier
        async def fire_due(self, now):
            self.due = None
            self.earlier.due = T0               # moves a deadline the tick has already read
            s.wake()

    earlier = Handler()
    s = Scheduler([earlier, Enqueuer(earlier)], now=lambda: T0, max_sleep_seconds=3600.0)
    task = asyncio.create_task(s.run())
    try:
        for _ in range(100):
            if earlier.fired: break
            await asyncio.sleep(0.01)
        assert earlier.fired == [T0]
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)


async def test_stop_raised_during_the_extra_look_ends_the_loop_at_once():
    class Stopping(Handler):
        async def fire_due(self, now):
            self.fired.append(now)
            if len(self.fired) == 1: s.wake() # the deadline stays due: the extra look fires again
            else:
                self.due = None               # nothing is left to limit the wait
                s.stop()                      # raised while the extra look is still running
    h = Stopping(T0)
    s = Scheduler([h], now=lambda: T0)
    task = asyncio.create_task(s.run())
    await asyncio.wait_for(task, 1.0)
    assert len(h.fired) == 2


async def test_other_tasks_get_a_turn_between_a_tick_and_the_extra_look():
    seen = []
    class Waking(Handler):
        async def fire_due(self, now):
            self.fired.append(now)
            if len(self.fired) == 1:
                asyncio.get_running_loop().call_soon(seen.append, "other task")   # queued already
                s.wake()                         # the deadline stays due: the extra look fires again
            else:
                seen.append("extra look")
                self.due = None
                s.stop()
    s = Scheduler([Waking(T0)], now=lambda: T0)
    await asyncio.wait_for(s.run(), 1.0)
    assert seen == ["other task", "extra look"]


async def test_a_failing_handler_is_retried_at_most_once_per_max_sleep():
    class Bad(Handler):
        async def fire_due(self, now):
            self.fired.append(now)
            raise RuntimeError("boom")
    bad = Bad(T0)
    s = Scheduler([bad], now=lambda: T0, max_sleep_seconds=0.05)
    task = asyncio.create_task(s.run())
    try:
        await asyncio.sleep(0.3)
        assert 2 <= len(bad.fired) <= 12        # about six attempts in 0.3 s, not hundreds
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)


async def test_a_wake_retries_a_failed_handler_before_the_retry_interval():
    class Flaky(Handler):
        async def fire_due(self, now):
            self.fired.append(now)
            if len(self.fired) == 1: raise RuntimeError("boom")
            self.due = None
    h = Flaky(T0)
    s = Scheduler([h], now=lambda: T0, max_sleep_seconds=3600.0)
    task = asyncio.create_task(s.run())
    try:
        for _ in range(100):
            if h.fired: break
            await asyncio.sleep(0.01)
        s.wake()
        for _ in range(100):
            if len(h.fired) >= 2: break
            await asyncio.sleep(0.01)
        assert len(h.fired) == 2
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)


async def test_sleep_is_capped_by_max_sleep_seconds_even_for_a_far_deadline():
    h = Handler(T0 + timedelta(days=1))
    s = Scheduler([h], now=lambda: T0, max_sleep_seconds=0.02)
    task = asyncio.create_task(s.run())
    try:
        await asyncio.sleep(0.1)
        assert h.fired == []
        h.due = T0                           # becomes due without anyone calling wake()
        for _ in range(100):
            if h.fired: break
            await asyncio.sleep(0.01)
        assert h.fired == [T0]
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)
