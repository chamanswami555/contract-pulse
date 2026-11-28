"""Stage 2, the trip matcher: positions in, facts about planned trips out.

For start punctuality it answers one question for every planned trip: did the
bus leave the first stop within the relaxation? For arrival punctuality: did
it reach the last stop within the relaxation of the arrival? It also reports
each time a bus on a trip stays above the speed limit.

Time here is event time: the time inside the packets, not the clock of the
machine. The matcher keeps a watermark, "the stream has reached this moment",
which is the newest packet time seen minus an allowed lateness. A decision
that needs silence ("the bus has still not left") is taken when the watermark
passes the deadline. So the same stream gives the same answers at any speed,
live or replayed.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass

from contract_pulse.events import Position, TripEvent
from contract_pulse.geo import distance_m
from contract_pulse.scenario import Trip

AT_RISK = "start_at_risk"
RESULT = "start_result"
DEPARTED_LATE = "departed_late"
OVERSPEED = "overspeed"
ARRIVAL = "arrival_result"


@dataclass(slots=True)
class _TripState:
    trip: Trip
    armed: bool = False
    departed: bool = False
    result_sent: bool = False
    judged: bool = False  # the start got a real result, so the arrival is judged too
    arrival_sent: bool = False


class TripMatcher:
    def __init__(
        self,
        plan: list[Trip],
        *,
        relaxation_s: int,
        warn_after_s: int,
        depart_radius_m: float = 30.0,
        moving_kmh: float = 3.0,
        early_allow_s: int = 120,
        allowed_lateness_s: int = 30,
        lanes: int = 1,
        overspeed_kmh: float | None = None,
        overspeed_min_s: int = 20,
        arrival_relaxation_pct: float | None = None,
        arrival_relaxation_max_s: int = 900,
        arrive_radius_m: float = 30.0,
        arrival_silence_s: int = 60,
    ) -> None:
        self._arrival_pct = arrival_relaxation_pct
        self._arrival_max_ms = arrival_relaxation_max_s * 1000
        self._arrive_radius_m = arrive_radius_m
        self._arrival_silence_ms = arrival_silence_s * 1000
        self._arrival_timers: list[tuple[int, str]] = []
        self._overspeed_kmh = overspeed_kmh
        self._overspeed_min_ms = overspeed_min_s * 1000
        self._enroute: dict[str, Trip] = {}  # bus -> the trip it last left for
        self._over: dict[str, tuple[int, bool]] = {}  # bus -> (above the limit since, reported)
        self._relaxation_ms = relaxation_s * 1000
        self._depart_radius_m = depart_radius_m
        self._moving_kmh = moving_kmh
        self._early_allow_ms = early_allow_s * 1000
        self._lateness_ms = allowed_lateness_s * 1000
        self._watermark_ms = 0
        self._states: dict[str, _TripState] = {}
        self._queue_by_bus: dict[str, list[_TripState]] = {}
        self._next_by_bus: dict[str, int] = {}
        self._last_ts_by_bus: dict[str, int] = {}
        self._first_ts_by_bus: dict[str, int] = {}
        self._stream_start_ms: int | None = None
        # One lane for each partition of the input topic, with the newest time seen in it.
        self._lanes = max(1, lanes)
        self._lane_newest: dict[int, int] = {}
        self._newest_ms = 0
        self._warn_timers: list[tuple[int, str]] = []
        self._close_timers: list[tuple[int, str]] = []
        self._warn_after_ms = warn_after_s * 1000
        self.add_trips(plan)

    def add_trips(self, trips: list[Trip]) -> None:
        """Take more planned trips, for example the plan of the next day.

        They must be later than the trips each bus already has. A trip that is
        already known is skipped, so the same plan can be given twice.
        """
        for trip in sorted(trips, key=lambda t: (t.scheduled_start_ms, t.trip_id)):
            if trip.trip_id in self._states:
                continue
            state = _TripState(trip)
            if (
                self._stream_start_ms is not None
                and trip.scheduled_start_ms < self._stream_start_ms
            ):
                state.departed = state.result_sent = True  # nobody watched this start
            self._states[trip.trip_id] = state
            self._queue_by_bus.setdefault(trip.bus_id, []).append(state)
            self._next_by_bus.setdefault(trip.bus_id, 0)
            start = trip.scheduled_start_ms
            heapq.heappush(self._warn_timers, (start + self._warn_after_ms, trip.trip_id))
            heapq.heappush(self._close_timers, (start + self._relaxation_ms, trip.trip_id))
            if self._arrival_pct is not None:
                heapq.heappush(
                    self._arrival_timers, (self._arrival_deadline_ms(trip), trip.trip_id)
                )

    @property
    def watermark_ms(self) -> int:
        return self._watermark_ms

    def on_position(self, position: Position, lane: int = 0) -> list[TripEvent]:
        """Take one position. Returns the trip facts it settles, oldest first.

        `lane` is the partition the position was read from. The stream has
        "reached" a moment only when every lane has reached it: while a
        reader catches up, one partition can be read far ahead of another,
        and a bus in the slower one must not be counted late for that.
        """
        events: list[TripEvent] = []
        if self._stream_start_ms is None:
            self._begin(position.ts_ms)
        # A packet older than the last one of the same bus cannot move the bus.
        in_order = position.ts_ms >= self._last_ts_by_bus.get(position.bus_id, 0)
        if position.fix and in_order:
            before_ms = self._last_ts_by_bus.get(position.bus_id)
            self._first_ts_by_bus.setdefault(position.bus_id, position.ts_ms)
            self._last_ts_by_bus[position.bus_id] = position.ts_ms
            arrival = self._check_arrival(position, before_ms)
            if arrival is not None:
                events.append(arrival)
            departure = self._check_departure(position)
            if departure is not None:
                events.append(departure)
            speeding = self._check_overspeed(position)
            if speeding is not None:
                events.append(speeding)
        self._lane_newest[lane] = max(self._lane_newest.get(lane, 0), position.ts_ms)
        if len(self._lane_newest) >= self._lanes:
            reached_ms = min(self._lane_newest.values())
            self._newest_ms = max(self._newest_ms, reached_ms)
            self._watermark_ms = max(self._watermark_ms, reached_ms - self._lateness_ms)
        events.extend(self._fire_timers())
        return events

    def _begin(self, first_ts_ms: int) -> None:
        """Set aside the trips that were planned to start before the stream began.

        Nobody watched those starts, so they get no result, on time or late:
        no data is not the same as a late bus.
        """
        self._stream_start_ms = first_ts_ms
        for bus_id, queue in self._queue_by_bus.items():
            index = 0
            while index < len(queue) and queue[index].trip.scheduled_start_ms < first_ts_ms:
                queue[index].departed = True
                queue[index].result_sent = True
                index += 1
            self._next_by_bus[bus_id] = index

    def _current(self, bus_id: str) -> _TripState | None:
        queue = self._queue_by_bus.get(bus_id)
        if queue is None:
            return None
        index = self._next_by_bus[bus_id]
        while index < len(queue) and queue[index].departed:
            index += 1  # a trip that is over, or that nobody watched
        self._next_by_bus[bus_id] = index
        return queue[index] if index < len(queue) else None

    def _check_departure(self, position: Position) -> TripEvent | None:
        state = self._current(position.bus_id)
        if state is None:
            return None
        trip = state.trip
        if position.ts_ms < trip.scheduled_start_ms - self._early_allow_ms:
            return None
        away_m = distance_m(position.lat, position.lon, trip.origin.lat, trip.origin.lon)
        if away_m <= self._depart_radius_m:
            state.armed = True
            return None
        if not state.armed or position.speed_kmh < self._moving_kmh:
            return None

        state.departed = True
        self._next_by_bus[position.bus_id] += 1
        self._enroute[position.bus_id] = trip
        delay_ms = position.ts_ms - trip.scheduled_start_ms
        delay_s = max(0, delay_ms // 1000)
        if state.result_sent:
            return self._event(DEPARTED_LATE, trip, position.ts_ms, None, delay_s, "departed")
        state.result_sent = state.judged = True
        on_time = delay_ms <= self._relaxation_ms
        return self._event(RESULT, trip, position.ts_ms, on_time, delay_s, "departed")

    def _arrival_deadline_ms(self, trip: Trip) -> int:
        """Scheduled arrival plus the relaxation: a share of the trip time, with a ceiling."""
        planned_ms = trip.scheduled_end_ms - trip.scheduled_start_ms
        relaxation_ms = min(
            int(planned_ms * (self._arrival_pct or 0.0) / 100), self._arrival_max_ms
        )
        return trip.scheduled_end_ms + relaxation_ms

    def _check_arrival(self, position: Position, before_ms: int | None) -> TripEvent | None:
        """The bus reaches the last stop of the trip it left for.

        A bus is on a trip only after the matcher saw it leave, so the start
        of that trip has a result.

        `before_ms` is the time of the packet before this one. If the bus
        was silent across the deadline and is at the stop when it is seen
        again, nobody saw when it arrived, and the arrival gets no result.
        """
        trip = self._enroute.get(position.bus_id)
        if trip is None or self._arrival_pct is None:
            return None
        state = self._states[trip.trip_id]
        if state.arrival_sent:
            return None
        away_m = distance_m(position.lat, position.lon, trip.destination.lat, trip.destination.lon)
        if away_m > self._arrive_radius_m:
            return None
        state.arrival_sent = True
        deadline_ms = self._arrival_deadline_ms(trip)
        on_time = position.ts_ms <= deadline_ms
        silent = before_ms is None or position.ts_ms - before_ms > self._arrival_silence_ms
        if not on_time and silent and (before_ms is None or before_ms <= deadline_ms):
            return None
        return self._arrival_event(trip, position.ts_ms, on_time, "arrived")

    def _arrival_event(self, trip: Trip, ts_ms: int, on_time: bool, evidence: str) -> TripEvent:
        return TripEvent(
            event_id=f"{trip.trip_id}:{ARRIVAL}",
            kind=ARRIVAL,
            trip_id=trip.trip_id,
            bus_id=trip.bus_id,
            route_id=trip.route_id,
            depot_id=trip.depot_id,
            scheduled_start_ms=trip.scheduled_start_ms,
            deadline_ms=self._arrival_deadline_ms(trip),
            ts_ms=ts_ms,
            on_time=on_time,
            delay_s=max(0, (ts_ms - trip.scheduled_end_ms) // 1000),
            evidence=evidence,
        )

    def _check_overspeed(self, position: Position) -> TripEvent | None:
        """One fact for each time a bus on a trip stays above the speed limit."""
        trip = self._enroute.get(position.bus_id)
        limit = self._overspeed_kmh
        if limit is None or trip is None or position.speed_kmh <= limit:
            self._over.pop(position.bus_id, None)
            return None
        since_ms, reported = self._over.get(position.bus_id, (position.ts_ms, False))
        lasted_ms = position.ts_ms - since_ms
        if reported or lasted_ms < self._overspeed_min_ms:
            self._over[position.bus_id] = (since_ms, reported)
            return None
        self._over[position.bus_id] = (since_ms, True)
        return TripEvent(
            event_id=f"{trip.trip_id}:overspeed:{since_ms}",
            kind=OVERSPEED,
            trip_id=trip.trip_id,
            bus_id=trip.bus_id,
            route_id=trip.route_id,
            depot_id=trip.depot_id,
            scheduled_start_ms=trip.scheduled_start_ms,
            deadline_ms=position.ts_ms,
            ts_ms=position.ts_ms,
            on_time=None,
            delay_s=lasted_ms // 1000,
            evidence=(
                f"{position.speed_kmh:.0f} km/h for {lasted_ms // 1000} s, limit {limit:.0f} km/h"
            ),
        )

    def _watched(self, state: _TripState) -> bool:
        """Was the bus seen at or before the planned start of this trip?

        If its first packet came later, nobody saw the start, and the trip
        gets no warning and no result: no data is not the same as a late bus.
        """
        first_seen = self._first_ts_by_bus.get(state.trip.bus_id)
        if first_seen is not None and first_seen <= state.trip.scheduled_start_ms:
            return True
        state.departed = state.result_sent = True
        return False

    def _fire_timers(self) -> list[TripEvent]:
        """Settle what the passing of time settles.

        A warning is advice, so it fires on the newest packet time, at once.
        A result is final, so it waits for the watermark: a packet that is a
        little late can still show that the bus left, or arrived, in time.
        A deadline is passed only when the clock is strictly after it: a bus
        that leaves exactly at the end of the relaxation is on time.
        """
        events: list[TripEvent] = []
        while self._warn_timers and self._warn_timers[0][0] < self._newest_ms:
            due_ms, trip_id = heapq.heappop(self._warn_timers)
            state = self._states[trip_id]
            if not state.departed and not state.result_sent and self._watched(state):
                events.append(self._event(AT_RISK, state.trip, due_ms, None, None, "not_departed"))
        while self._close_timers and self._close_timers[0][0] < self._watermark_ms:
            due_ms, trip_id = heapq.heappop(self._close_timers)
            state = self._states[trip_id]
            if not state.departed and not state.result_sent and self._watched(state):
                state.result_sent = state.judged = True
                events.append(self._event(RESULT, state.trip, due_ms, False, None, "window_closed"))
        while self._arrival_timers and self._arrival_timers[0][0] < self._watermark_ms:
            due_ms, trip_id = heapq.heappop(self._arrival_timers)
            state = self._states[trip_id]
            if state.judged and not state.arrival_sent:
                state.arrival_sent = True
                # Late only if the bus was seen after the deadline, away from the stop.
                # A bus that went silent gets no result: no data is not a late bus.
                # Silence is the subject of the data availability rule.
                seen_ms = self._last_ts_by_bus.get(state.trip.bus_id, 0)
                if seen_ms > due_ms:
                    events.append(self._arrival_event(state.trip, due_ms, False, "not_arrived"))
        return events

    def _event(
        self,
        kind: str,
        trip: Trip,
        ts_ms: int,
        on_time: bool | None,
        delay_s: int | None,
        evidence: str,
    ) -> TripEvent:
        return TripEvent(
            event_id=f"{trip.trip_id}:{kind}",
            kind=kind,
            trip_id=trip.trip_id,
            bus_id=trip.bus_id,
            route_id=trip.route_id,
            depot_id=trip.depot_id,
            scheduled_start_ms=trip.scheduled_start_ms,
            deadline_ms=trip.scheduled_start_ms + self._relaxation_ms,
            ts_ms=ts_ms,
            on_time=on_time,
            delay_s=delay_s,
            evidence=evidence,
        )
