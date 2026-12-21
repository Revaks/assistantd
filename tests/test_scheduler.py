import asyncio
import contextlib
import logging
import threading
import time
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


class LoopStarved(BaseException):
    """Raised inside a handler by a test's watchdog: not an Exception, so the scheduler cannot swallow it."""


@contextlib.contextmanager
def starve_alarm():
    """A loop that is starved synchronously can time nothing out: a thread flags it after two seconds."""
    starved = threading.Event()
    watchdog = threading.Timer(2.0, starved.set)
    watchdog.daemon = True
    watchdog.start()
    try:
        yield starved
    finally:
        watchdog.cancel()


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


async def test_one_wake_from_outside_costs_exactly_one_look():
    h = Handler()
    s = Scheduler([h], now=lambda: T0, max_sleep_seconds=3600.0)
    ticks = []
    tick = s.tick
    async def counting_tick(now=None):
        ticks.append(1)
        return await tick(now)
    s.tick = counting_tick
    task = asyncio.create_task(s.run())
    try:
        await asyncio.sleep(0.02)
        assert len(ticks) == 1
        s.wake()
        await asyncio.sleep(0.05)
        assert len(ticks) == 2          # the look the wake asked for, and no second one for the same wake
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
        started = time.monotonic()
        await asyncio.sleep(0.1)
        seconds = time.monotonic() - started
        # A rate, not a count: on a loaded machine the sleep lasts longer, the rate does not grow.
        assert 1 <= len(h.fired) <= 1000 * seconds      # about 100 per second, not tens of thousands
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)


async def test_a_stuck_handler_that_wakes_on_every_attempt_cannot_starve_the_loop():
    # asyncio.wait_for() returns from an already set event at once, without a single turn
    # to the event loop: such a handler would freeze everything else running on it.
    with starve_alarm() as starved:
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

        task = asyncio.create_task(s.run())
        try:
            started = time.monotonic()
            await asyncio.create_task(heartbeat())   # about 0.1 s during which the loop must keep serving
            seconds = time.monotonic() - started
            assert len(h.fired) <= 1000 * seconds    # about 100 attempts per second, not a spin
        finally:
            s.stop()
            outcome = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1.0)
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


async def test_a_wake_raised_during_the_look_earned_by_an_earlier_wake_is_not_lost():
    # Each look can earn the next one: a wake raised during a look must count just as much,
    # or the loop falls asleep on deadlines that were read before it, for good.
    class Reminders(Handler):
        async def fire_due(self, now):
            self.fired.append(now)
            sender.due = T0                   # work for the handler served before this one, twice in a row
            s.wake()
            if len(self.fired) == 2: self.due = None
    sender = Handler()
    s = Scheduler([sender, Reminders(T0)], now=lambda: T0, max_sleep_seconds=3600.0)
    task = asyncio.create_task(s.run())
    try:
        for _ in range(100):
            if len(sender.fired) >= 2: break
            await asyncio.sleep(0.01)
        assert sender.fired == [T0, T0]
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)


async def test_one_handlers_failure_does_not_hold_back_another_handlers_new_deadline(caplog):
    with starve_alarm() as starved:
        class Failing(Handler):
            async def fire_due(self, now):
                self.fired.append(now)
                if starved.is_set():
                    raise LoopStarved("the loop gave no time to other tasks for 2 s")
                sender.due = T0               # done before the failure: the handler served first is due now
                s.wake()
                raise RuntimeError("boom")
        failing = Failing(T0)
        sender = Handler()
        s = Scheduler([sender, failing], now=lambda: T0, max_sleep_seconds=3600.0)
        task = asyncio.create_task(s.run())
        try:
            with caplog.at_level(logging.ERROR, logger="assistantd.scheduler"):
                for _ in range(100):
                    if sender.fired: break
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.05)
            assert sender.fired == [T0] and len(failing.fired) == 1    # the other one is served; it waits
        finally:
            s.stop()
            outcome = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1.0)
    assert outcome == [None]


async def test_stop_raised_during_the_look_earned_by_a_wake_ends_the_loop():
    class Stopping(Handler):
        async def fire_due(self, now):
            self.fired.append(now)
            if len(self.fired) == 1: s.wake() # the deadline stays due: the next look fires again
            else:
                self.due = None               # nothing is left to limit the wait
                s.stop()                      # raised while that look is still running
    h = Stopping(T0)
    s = Scheduler([h], now=lambda: T0)
    task = asyncio.create_task(s.run())
    await asyncio.wait_for(task, 1.0)
    assert len(h.fired) == 2


async def test_other_tasks_get_a_turn_between_a_tick_and_the_next_look():
    seen = []
    class Waking(Handler):
        async def fire_due(self, now):
            self.fired.append(now)
            if len(self.fired) == 1:
                asyncio.get_running_loop().call_soon(seen.append, "other task")   # queued already
                s.wake()                         # the deadline stays due: the next look fires again
            else:
                seen.append("next look")
                self.due = None
                s.stop()
    s = Scheduler([Waking(T0)], now=lambda: T0)
    await asyncio.wait_for(s.run(), 1.0)
    assert seen == ["other task", "next look"]


async def test_a_failing_handler_is_retried_at_most_once_per_max_sleep():
    class Bad(Handler):
        async def fire_due(self, now):
            self.fired.append(now)
            raise RuntimeError("boom")
    bad = Bad(T0)
    s = Scheduler([bad], now=lambda: T0, max_sleep_seconds=0.05)
    task = asyncio.create_task(s.run())
    try:
        started = time.monotonic()
        await asyncio.sleep(0.3)
        seconds = time.monotonic() - started
        assert 2 <= len(bad.fired) <= 60 * seconds     # about 20 attempts per second, not 100
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)


async def test_a_handler_that_cannot_report_its_deadline_is_asked_again_after_max_sleep(caplog):
    class Broken(Handler):
        def next_due(self): raise RuntimeError("database is closed")
    s = Scheduler([Broken()], now=lambda: T0, max_sleep_seconds=0.05)
    with caplog.at_level(logging.ERROR, logger="assistantd.scheduler"):
        assert await s.tick(T0) is None
        assert await s.tick(T0) is None        # a tick right after the failure leaves it alone
        await asyncio.sleep(0.08)
        assert await s.tick(T0) is None        # the pause is over: asked again, and it fails again
    assert [r.getMessage() for r in caplog.records if r.name == "assistantd.scheduler"] == [
        "scheduler handler Broken could not report its deadline"] * 2


async def test_a_failed_handler_is_left_alone_until_its_retry_interval_is_over():
    class Flaky(Handler):
        async def fire_due(self, now):
            self.fired.append(now)
            if len(self.fired) == 1: raise RuntimeError("boom")
            self.due = None
    h = Flaky(T0)
    s = Scheduler([h], now=lambda: T0, max_sleep_seconds=0.05)
    task = asyncio.create_task(s.run())
    try:
        for _ in range(100):
            if h.fired: break
            await asyncio.sleep(0.01)
        s.wake()                               # new information does not shorten the pause of a failed handler
        await asyncio.sleep(0.02)
        assert len(h.fired) == 1
        for _ in range(100):
            if len(h.fired) >= 2: break
            await asyncio.sleep(0.01)
        assert len(h.fired) == 2
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)


async def test_a_failed_handler_is_asked_again_as_soon_as_its_interval_is_over(caplog):
    class Flaky(Handler):
        async def fire_due(self, now):
            self.fired.append(time.monotonic())
            if len(self.fired) == 1: raise RuntimeError("boom")
            self.due = None
    h = Flaky(T0)
    interval = 0.2                   # long enough that a stalled event loop cannot push the measure out of the window
    s = Scheduler([h], now=lambda: T0, max_sleep_seconds=interval)
    task = asyncio.create_task(s.run())
    try:
        with caplog.at_level(logging.ERROR, logger="assistantd.scheduler"):
            for _ in range(200):
                if len(h.fired) >= 2: break
                await asyncio.sleep(0.005)
        assert len(h.fired) == 2
        waited = h.fired[1] - h.fired[0]
        assert interval * 0.9 <= waited <= interval * 1.9       # the interval itself, not twice of it
    finally:
        s.stop()
        await asyncio.wait_for(task, 1.0)


async def test_a_failed_handler_is_asked_again_even_if_nothing_else_ever_happens(caplog):
    class Bad(Handler):
        async def fire_due(self, now):
            self.fired.append(now)
            raise RuntimeError("boom")
    bad = Bad(T0)
    s = Scheduler([bad], now=lambda: T0, max_sleep_seconds=0.02)
    task = asyncio.create_task(s.run())
    try:
        with caplog.at_level(logging.ERROR, logger="assistantd.scheduler"):
            await asyncio.sleep(0.15)
        assert 3 <= len(bad.fired) <= 1000     # no deadline, no wake: its own pause brings the next attempt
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
