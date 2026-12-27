"""Independent periodic jobs and the calendar reminder window."""

import asyncio
import time
from datetime import datetime, timedelta

from .business import calendar_notifications
from .services import CALENDAR_REFRESH, TZ, expand_calendar
from .transports import failure_kind


class Scheduler:
    """Run each job at most once at a time. A slow job skips only its own tick."""

    def __init__(self, jobs, log):
        self.jobs = jobs
        self.log = log
        self._running = {}

    async def _invoke(self, job, name, now):
        try:
            await job(now)
        except Exception as exc:
            self.log(f"{name} failed: {failure_kind(exc)}")

    def _schedule(self, group, now):
        for job in self.jobs:
            previous = self._running.get(job)
            if previous is None or previous.done():
                name = getattr(job, "__qualname__", type(job).__name__)
                self._running[job] = group.create_task(
                    self._invoke(job, name, now), name=f"huaji:{name}"
                )

    async def tick(self, now):
        async with asyncio.TaskGroup() as group:
            self._schedule(group, now)

    async def run(self):
        async with asyncio.TaskGroup() as group:
            while True:
                self._schedule(group, datetime.now(TZ))
                await asyncio.sleep(60)


class CalendarReminders:
    def __init__(self, config, services, enqueue, log):
        self.log = log
        self.config, self.services, self.enqueue = config, services, enqueue
        self._calendar = self._day = self._events = None
        self.last_success_at = self.last_failure_at = None
        self._fresh_calendar = None

    def _notifications(self, cal, now, rules, club):
        # The day-wide window covers all possible reminders until local midnight.
        # Re-evaluate the time and live rules every minute, even on a cache hit.
        if cal is not self._calendar or self._day != now.date():
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            self._events = expand_calendar(
                cal,
                start - timedelta(days=1),
                start + timedelta(days=9),
            )
            self._calendar, self._day = cal, now.date()
        return list(calendar_notifications(self._events, rules, now, club))

    async def tick(self, now):
        rules = self.config.get("calendar_reminders")
        if not self.config.get("calendar_enabled"):
            return
        url = self.config.get("calendar_url")
        club = self.config.get("club", {})

        def current():
            return (
                self.config.get("calendar_enabled")
                and url == self.config.get("calendar_url")
                and rules == self.config.get("calendar_reminders")
                and club == self.config.get("club", {})
            )

        # Never combine content from the old source with a new set of targets.
        try:
            cal = await self.services.calendar_data(max_age=CALENDAR_REFRESH)
        except Exception as exc:
            if url == self.config.get("calendar_url"):
                self.last_failure_at = time.time()
            self.log(f"calendar_refresh failed: {failure_kind(exc)}")
            if not rules or not current():
                return
            # The last good calendar may still be within the service's grace period.
            cal = await self.services.calendar_data()
        else:
            # A cache hit inside CALENDAR_REFRESH is still the same refresh.
            if (
                url == self.config.get("calendar_url")
                and cal is not self._fresh_calendar
            ):
                self._fresh_calendar = cal
                self.last_success_at = time.time()
        if not rules or not current():
            return
        jobs = await asyncio.to_thread(self._notifications, cal, now, rules, club)
        if not current():
            return
        for key, origin, text, due in jobs:
            try:
                self.enqueue(key, origin, text, due)
            except ValueError as exc:  # Invalid text size or QueueFull.
                self.log(f"calendar_enqueue failed: {failure_kind(exc)}")
