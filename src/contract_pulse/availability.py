"""Data availability: how much of the fleet's data arrived.

The contract deducts money when the data availability of a fleet in a month
is below a level (Schedule S, "Data Unavailability"). The text does not say
how the percentage is measured. This project measures it in bus-minutes:

- A minute counts when the stream was alive around it: at least one bus sent
  data in that minute, in the minute before it and in the minute after it.
  The first and the last minute of a stretch of data are not full minutes,
  and a minute in which no bus at all sent data is a fault of the link or a
  sleeping depot, not of a bus. Those minutes are not measured.
- In a minute that counts, every bus of the fleet is expected. A bus is there
  if at least one valid packet of it has a time inside that minute.

The watch works in event time, like the trip matcher: a window of minutes is
closed when the watermark of the stream has passed its end. A packet that
comes after that is not counted.
"""

from __future__ import annotations

from collections.abc import Iterable

from contract_pulse.events import DataWindow, Position

MINUTE_MS = 60_000
SILENT_LIST_MAX = 20


class DataWatch:
    def __init__(self, depot_id: str, bus_ids: Iterable[str], *, window_s: int = 300) -> None:
        if window_s < 60 or window_s % 60:
            raise ValueError("window_s must be a whole number of minutes")
        self._depot_id = depot_id
        self._fleet = frozenset(bus_ids)
        self._window_ms = window_s * 1000
        self._heard: dict[int, set[str]] = {}  # minute number -> the buses heard in it
        self._alive: set[int] = set()  # minutes with data, kept for their neighbours
        self._closed_ms = 0  # every minute before this moment is settled

    def on_position(self, position: Position) -> None:
        if position.bus_id not in self._fleet or position.ts_ms < self._closed_ms:
            return
        minute = position.ts_ms // MINUTE_MS
        self._heard.setdefault(minute, set()).add(position.bus_id)
        self._alive.add(minute)

    def close(self, watermark_ms: int) -> list[DataWindow]:
        """The windows that ended at or before the watermark, oldest first."""
        limit_ms = watermark_ms // self._window_ms * self._window_ms
        if limit_ms <= self._closed_ms:
            return []
        windows: dict[int, list[set[str]]] = {}
        for minute in sorted(m for m in self._heard if m * MINUTE_MS < limit_ms):
            heard = self._heard.pop(minute)
            if minute - 1 in self._alive and minute + 1 in self._alive:
                windows.setdefault(minute * MINUTE_MS // self._window_ms, []).append(heard)
        self._closed_ms = limit_ms
        last_settled = limit_ms // MINUTE_MS - 1
        self._alive = {m for m in self._alive if m >= last_settled}

        out: list[DataWindow] = []
        for index, minutes in windows.items():
            start_ms = index * self._window_ms
            silent = sorted(self._fleet.difference(*minutes))
            out.append(
                DataWindow(
                    event_id=f"{self._depot_id}:data:{start_ms}",
                    depot_id=self._depot_id,
                    start_ms=start_ms,
                    end_ms=start_ms + self._window_ms,
                    expected=len(self._fleet) * len(minutes),
                    received=sum(len(heard) for heard in minutes),
                    silent_buses=silent[:SILENT_LIST_MAX],
                )
            )
        return out
