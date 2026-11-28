# Contract Pulse

**Live contract money at risk for a bus depot, from the vehicle data stream.**

A bus operator on a Gross Cost Contract loses money for late starts, speeding and
missing data. Today the operator sees that money in a notice after the event, or
in the monthly bill. Contract Pulse reads the live vehicle stream and shows, in
rupees and while there is still time to act:

- how much the depot would lose if the month closed now,
- which bus is about to cause the next loss, with a countdown,
- the clause and the event behind every rupee.

In the synthetic demo month (100 buses, monthly fees of Rs 3.3 crore) the screen
opens at **Rs 9.89 lakh at risk**, warns **3 minutes before** each late start, and
prices the next late start at **Rs 745**. Every figure is computed by the pipeline
from the stream; all data is synthetic.

![The Contract Pulse screen: the money at risk, the rules, and two buses at risk with a countdown](docs/screen.png)

## The problem, in the words of a public contract

The rules come from a public tender: the Gross Cost Contract for electric buses
of the PM E-DRIVE scheme (concession agreement, Article 20 and Schedule S).

| Rule | What the contract says | In this project |
|---|---|---|
| Start punctuality, clause 20.4 | 90% of trips must start on time, with 5 minutes of relaxation. Every 1% below costs 1% of the Monthly Fees. | live |
| Overspeeding, Schedule S, Table E | A category E infraction: Rs 3,000 for each event. The infractions of category E have no cap. | live |
| Arrival punctuality, clause 20.4 | 80% of trips must arrive on time. The relaxation is 10% of the trip time, 15 minutes at most. Every 1% below costs 1% of the Monthly Fees. | live |
| Data availability, Schedule S, part 3 | Below 98% for the fleet in a month: 1% of the Monthly Fees is deducted, with no cap. | live |

The rules are data, not code. They live in one file,
[`contracts/ebus-gcc.toml`](contracts/ebus-gcc.toml). Another contract is
another file.

Three points of the text need care, and the contract file states how the
engine reads them:

- The clause says "for every 1% reduction" and does not say what a part of a
  percent costs. The contract file has a switch for the two readings
  (`step_mode`: `pro_rata` or `full_percent`).
- Start and arrival punctuality are each charged. If the Authority finds that
  the late arrivals are a direct result of the late starts, it charges only
  one of the two. That is a finding of the Authority, not a fact in the
  stream. So the engine charges both, under the one cap of 10% of the Monthly
  Fees for all indicators, and the screen says how much the finding would
  take off.
- Schedule S does not say how data availability is measured. This project
  measures bus-minutes: of the minutes in which the stream was alive, the
  share in which a bus sent at least one valid packet. The screen shows how
  many bus-hours of silence are left before the deduction, and which buses
  are silent now.

## How it works

The pipeline is five blocks, each one a Condense application. They talk only
through Kafka topics.

```mermaid
flowchart LR
    SIM["bus simulator<br/>(Input Connector)"] -->|telemetry_raw| GATE["gate<br/>(Transform)"]
    GATE -->|telemetry_clean| TRIPS["trip matcher<br/>(Transform)"]
    GATE -->|telemetry_rejected| BAD[(bad packets,<br/>with a reason)]
    TRIPS -->|trip_events| ENGINE["contract engine<br/>(Transform)"]
    ENGINE -->|money_state| DASH["dashboard<br/>(Output Connector)"]
    ENGINE -->|money_ledger| DASH
    ENGINE -->|alerts| DASH
    GATE -->|telemetry_clean| DASH
    TRIPS -->|trip_events| DASH
    DASH -->|control| SIM
```

| Block | What it does |
|---|---|
| Bus simulator | Makes the location packets of a synthetic fleet that follows a deployment plan. A fault changes what a bus does; it never writes a result. |
| Gate | Checks every packet (frame, checksum, field ranges, known device, duplicate). A bad packet leaves with a reason code. |
| Trip matcher | Finds, from positions alone, whether each planned trip started and arrived inside its relaxation, and whether a bus stayed above the speed limit. Counts how much of the fleet's data arrived. |
| Contract engine | Applies the contract file. Writes the state of each rule, a ledger entry for every change of money, and alerts. |
| Dashboard | Folds the output topics into one picture and serves the screen. It can put a fault into the demo through the control topic. |

All five blocks are one container image. The variable `CP_ROLE` chooses the role.

The full description is in [`docs/architecture.md`](docs/architecture.md).

### Design points

- **Event time.** Decisions use the time inside the packets, not the clock of
  the machine. A decision that needs silence ("the bus has still not left") is
  taken when the stream has passed the deadline. The same stream gives the same
  answers at any speed.
- **Two partitions.** The stream "has reached" a moment only when every
  partition of the input topic has reached it. A reader that catches up on one
  partition first does not count a bus of the other partition as late.
- **No data is not a late bus.** A late result needs unbroken data. If a
  device was silent for more than a minute at a moment that matters, nobody
  saw what the bus did: the trip gets no warning and no result, on time or
  late. Silence is charged by its own rule, data availability, and only
  there. A bus that is seen leaving or arriving in time is on time, whatever
  came before.
- **At least once, and safe to repeat.** Outputs are flushed before the input
  position is saved. Every message has an id that is the same on a repeat, and
  every reader drops an id it has seen.
- **Restart with a short retention.** The cluster keeps a message for 30
  minutes. Each money message carries the engine's counters and its input
  position, so the engine continues from its newest money message and counts no
  trip twice.
- **Exact money.** Percentages are fractions and money is integer paise. There
  is no float in a money figure.

## Run it on a laptop

You need [uv](https://docs.astral.sh/uv/). No broker is needed for these steps.

```sh
uv sync
uv run pytest                      # the test suite
uv run contract-pulse run-local    # the morning of the demo depot, as text
uv run contract-pulse preview      # the screen on http://127.0.0.1:8080/
```

`preview` runs the generator and all stages in one process. To allow the demo
fault control in the preview, set `CP_CONTROL_TOKEN` to 16 characters or more
before you start it.

## Run it on Condense

1. Create the eight topics of a run in the Kafka dashboard. With the prefix
   `team` and the run `r1` they are `team_cp_r1_telemetry_raw`,
   `team_cp_r1_telemetry_clean`, `team_cp_r1_telemetry_rejected`,
   `team_cp_r1_trip_events`, `team_cp_r1_money_state`, `team_cp_r1_money_ledger`,
   `team_cp_r1_alerts` and `team_cp_r1_control`.
2. Create an application, open its editor, and clone this repository into the
   workspace.
3. Add the variables from [`condense/variables.json`](condense/variables.json)
   ("Add Variables", then "Upload JSON").
4. Publish the workspace three times: as a Transform, as an Input Connector and
   as an Output Connector.
5. Deploy five blocks. Each one gets its role in `CP_ROLE`:
   `gate`, `trips` and `engine` from the Transform, `dashboard` from the Output
   Connector, and `simulator` from the Input Connector, last.

### Variables

| Variable | Meaning |
|---|---|
| `CP_ROLE` | `simulator`, `gate`, `trips`, `engine` or `dashboard` |
| `CP_PREFIX` | Workspace prefix. Every topic and group starts with it and an underscore. A block refuses to start with a topic outside the prefix. |
| `CP_RUN` | Name of a demo run. A new value gives a fresh set of topics. |
| `CP_SIM_START`, `CP_SIM_SPEED` | Simulator: local start time of the simulated day, and how many times faster than real time it runs. |
| `CP_SIM_EPOCH` | Simulator: the real UTC time at which the run began, for example `2026-11-28T03:30:00Z`. With it, a simulator that starts again goes on at the right simulated time. Empty: the run begins when the block starts, and the start log line prints the value to keep. |
| `CP_HTTP_PORT` | Dashboard: the port of the screen. |
| `CP_CONTROL_TOKEN` | Dashboard: 16 characters or more to allow demo faults. Empty: the fault route is closed. |
| `KAFKA_BOOTSTRAP_SERVERS`, `KAFKA_SECURITY_PROTOCOL`, `KAFKA_SASL_MECHANISM`, `KAFKA_SASL_USERNAME`, `KAFKA_SASL_PASSWORD` | Broker sign-in. A block refuses to start with a missing or placeholder password. |

No real address and no secret is in this repository. See
[`.env.example`](.env.example).

## The data generator and the demo

- The depot, the buses, the stops and the month-to-date figures are invented.
  They come from [`scenarios/demo-depot.toml`](scenarios/demo-depot.toml), which
  [`scripts/make_demo_scenario.py`](scripts/make_demo_scenario.py) writes.
- The same scenario always gives the same stream.
- Day 0 has a scripted fault: a blocked depot gate holds back 12 buses of two
  routes between 06:10 and 06:40. Nine start late. Three leave in time after
  the warning, and the screen shows the money they kept.
- Later days get late starts, slow trips, overspeed episodes and silent
  devices by a fixed rule from the trip id or the bus. A slow trip arrives
  late, and it can make the next start of the same bus late too. On half of
  the bus-days a device is silent for 8 to 30 minutes. The generator jumps
  over the night, so the screen is alive at any hour.
- On the screen, "Put a fault into the demo" holds back the next buses of a
  route. The pipeline is not told; it finds the late starts from the positions.

## Checks

```sh
uv run ruff check .
uv run mypy
uv run pytest
scripts/smoke.sh <env-file> 60 <run>    # four blocks against a real broker
```

## Limits

- Four of the contract's rules are live. Trip frequency, the other
  indicators and the other infractions are not built.
- Data availability is measured on location packets only. The contract also
  lists vehicle health data (battery, charging, doors), which this stream
  does not carry.
- A minute in which no bus at all sent data is not measured: it is taken as
  a fault of the link, not of the buses.
- The big figures and the warnings of the screen are about start punctuality.
  Arrival punctuality and overspeeding are in the rules table and the ledger.
- The synthetic month meets the arrival guarantee, so the case "both rules
  below their level" is shown by the tests, not by the demo.
- The packet layout follows the style of AIS 140 devices (an ASCII line with a
  checksum). It is this project's own synthetic layout, not a certified
  implementation of any state's protocol.
- A bus that never runs a trip blocks the matching of its later trips.
- A packet that arrives after a result is final gives no correction.
- If the engine is down for longer than the retention of the cluster, it starts
  again from the opening figures of the month.
- The screen has one mode (light) and one language.

## Licence

MIT. See [`LICENSE`](LICENSE).
