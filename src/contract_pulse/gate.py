"""Stage 1, the gate: raw device lines in, trusted positions out.

Nothing after this stage reads a raw line. A line that fails a check is not
dropped in silence: it leaves as a `Rejected` message with a reason code, so
the count of bad data is itself visible.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict

from contract_pulse.ais140 import PacketError, parse
from contract_pulse.events import Position, Rejected
from contract_pulse.scenario import Scenario

MAX_RAW_KEPT = 256


# A packet with a time more than this ahead of the newest time of the fleet is held back,
# until this many devices say the same. One device with a wrong clock cannot move the
# time of the stream. A whole fleet after a night without data can.
AHEAD_LIMIT_MS = 600_000
AHEAD_QUORUM = 3


class Gate:
    def __init__(self, scenario: Scenario, *, remember_per_device: int = 512) -> None:
        self._bus_by_imei = {bus.imei: bus for bus in scenario.buses}
        self._remember = remember_per_device
        self._seen: dict[str, OrderedDict[tuple[int, int], None]] = {}
        self._fleet_newest_ms = 0
        self._ahead: set[str] = set()  # devices that report a time far ahead of the fleet

    def process(self, raw: str) -> Position | Rejected:
        try:
            packet = parse(raw)
        except PacketError as error:
            return self._reject(raw, error.reason, error.detail)

        bus = self._bus_by_imei.get(packet.imei)
        if bus is None:
            return self._reject(raw, "unknown_device", "")
        if bus.registration != packet.registration:
            return self._reject(raw, "registration_mismatch", "")

        if self._fleet_newest_ms and packet.ts_ms > self._fleet_newest_ms + AHEAD_LIMIT_MS:
            self._ahead.add(packet.imei)
            if len(self._ahead) < AHEAD_QUORUM:
                return self._reject(raw, "clock_ahead", "")
            self._ahead.clear()  # enough devices agree: the time has really moved
        else:
            self._ahead.discard(packet.imei)
        self._fleet_newest_ms = max(self._fleet_newest_ms, packet.ts_ms)

        seen = self._seen.setdefault(packet.imei, OrderedDict())
        key = (packet.ts_ms, packet.seq)
        if key in seen:
            return self._reject(raw, "duplicate", "")
        seen[key] = None
        if len(seen) > self._remember:
            seen.popitem(last=False)

        return Position(
            event_id=f"{packet.imei}:{packet.ts_ms}:{packet.seq}",
            bus_id=bus.bus_id,
            imei=packet.imei,
            ts_ms=packet.ts_ms,
            lat=packet.lat,
            lon=packet.lon,
            speed_kmh=packet.speed_kmh,
            heading_deg=packet.heading_deg,
            ignition=packet.ignition,
            fix=packet.fix,
            live=packet.live,
            seq=packet.seq,
        )

    @staticmethod
    def _reject(raw: str, reason: str, detail: str) -> Rejected:
        digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:24]
        return Rejected(
            event_id=f"rej:{digest}", reason=reason, detail=detail, raw=raw[:MAX_RAW_KEPT]
        )
