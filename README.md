# Contract Pulse

**Live contract money at risk for a bus depot, from the vehicle data stream.**

Live demo (synthetic data): <https://app.condense.io/80096560-283e-4ff4-b270-d96c867025a6>

![The Contract Pulse screen: the money at risk, four contract rules, and two buses at risk with a countdown](docs/screen.png)

## The problem

A city bus operator on a Gross Cost Contract is paid for each kilometre. The
contract has rules, and each rule has money on it. The transport authority
measures the rules from the vehicle data and takes the money off the monthly
bill.

One rule as an example: 90% of the trips of a month must start on time. Every
1% below that costs 1% of the Monthly Fees. For a depot of 100 buses in our
synthetic contract, 1% is Rs 3.3 lakh.

Today the operator sees this money after the event: in a notice, or in the
bill of the month. At that time nobody can change it. But the data that proves
each late start was in the stream at the minute it happened.

## What Contract Pulse does

It reads the live vehicle stream and shows, in rupees and while there is still
time to act:

- how much the depot would lose if the month closed now,
- which bus is about to cause the next loss, with a countdown and an action,
- the clause and the cause behind every rupee.

In the synthetic demo month the screen opens at **Rs 9.89 lakh at risk**. It
warns **3 minutes before** the deadline of each late start, and it prices the
next late start at **Rs 745**. When a warned bus still leaves in time, the
screen shows the money that was kept.

## How it works: one late bus

Bus EB-048 was due to leave at 16:45. This is what the five blocks do with its
location packet at 16:47.

![The demo flow: bus simulator, gate, trip matcher, contract engine and dashboard, each with what it does to the packet of bus EB-048, and the three possible outcomes three minutes later](docs/flow-demo.png)

How we solved it, in three decisions:

1. **A stream, not a report.** The pipeline is five small blocks on
   [Condense](https://www.condense.io/), joined only by Kafka topics. Each
   block does one job and can be started again without the others.
2. **The contract is data.** The levels, the relaxations and the money are in
   one file, [`contracts/ebus-gcc.toml`](contracts/ebus-gcc.toml), with the
   clause numbers of a public tender. Another contract is another file.
3. **A figure must be safe to trust.** A bus is called late only with proof in
   the data. A silent device is never a late bus. Money is counted in whole
   paise. A block that starts again counts no trip twice.

| Block | Type on Condense | What it does |
|---|---|---|
| Bus simulator | Input Connector | Makes the location packets of 100 synthetic buses that follow a timetable. A fault only changes what a bus does; it never writes a result. |
| Gate | Transform | Checks every packet: frame, checksum, field ranges, known device, repeat, and a device clock far ahead of the fleet. |
| Trip matcher | Transform | Turns positions into facts about planned trips: started, at risk, arrived, too fast. Counts how much of the fleet's data arrived. |
| Contract engine | Transform | Applies the contract file. Writes the state of each rule, a ledger entry for every change of money, and alerts. |
| Dashboard | Output Connector | Reads the topics and serves the screen. It can put a fault into the demo. |

The full design is in [`docs/architecture.md`](docs/architecture.md).

## How a real depot would use it

The public tender asks for a tracking unit on every bus (AIS 140) and for its
live data. So a real depot has the stream already. It needs three things to
run Contract Pulse on it.

![The real-life flow: the tracking unit on each bus sends packets to the operator's telematics server; an input connector on Condense reads that stream; the gate, the trip matcher, the contract engine and the dashboard are the same as in the demo; the depot adds its deployment plan and its contract; the control room and the contract team use the screen](docs/flow-real.png)

1. **An input connector** that reads the packets of the depot's own devices
   into a Kafka topic. It takes the place of the simulator.
2. **The deployment plan**: buses, routes, stops and start times. The trip
   matcher compares the stream with it.
3. **The contract values** in the contract file. No code changes.

What is ready and what is not:

- Ready: the gate, the trip matcher, the contract engine and the dashboard,
  with four rules, running on Condense.
- Not ready: the connector for a real device format (the demo uses its own
  packet layout in the style of AIS 140), the other rules of the contract,
  and tests on real data.

## The rules that are live

The rules come from a public tender: the Gross Cost Contract for electric
buses of the PM E-DRIVE scheme (concession agreement, Article 20 and
Schedule S). The money values in the demo are synthetic.

| Rule | What the contract says | How the stream shows it |
|---|---|---|
| Start punctuality, clause 20.4 | 90% of trips must start on time, with 5 minutes of relaxation. Every 1% below costs 1% of the Monthly Fees. | The bus is still at its first stop after the deadline. |
| Arrival punctuality, clause 20.4 | 80% of trips must arrive on time. The relaxation is 10% of the trip time, 15 minutes at most. Every 1% below costs 1% of the Monthly Fees. | The bus is still on the road after the deadline. |
| Overspeeding, Schedule S, Table E | Rs 3,000 for each event. Category E has no cap. | A bus on a trip stays above the limit for 20 seconds. |
| Data availability, Schedule S, part 3 | Below 98% for the fleet in a month: 1% of the Monthly Fees is deducted, with no cap. | Minutes in which a bus sent no valid packet. |

Three points of the text need a reading. The contract file states the one the
engine takes:

- The clause says "for every 1% reduction" and does not say what a part of a
  percent costs. The file has a switch: `step_mode` is `pro_rata` or
  `full_percent`.
- Start and arrival punctuality are each charged, under one cap of 10% of the
  Monthly Fees for all indicators. If the Authority finds that the late
  arrivals are a direct result of the late starts, it charges only one of the
  two. That is a finding of the Authority, not a fact in the stream. The
  screen says how much it would take off.
- Schedule S does not say how data availability is measured. This project
  counts bus-minutes: of the minutes in which the stream was alive, the share
  in which a bus sent at least one valid packet.

## Run it on a laptop

You need [uv](https://docs.astral.sh/uv/). No broker is needed.

```sh
uv sync
uv run pytest                      # the test suite
uv run contract-pulse run-local    # the morning of the demo depot, as text
uv run contract-pulse preview      # the screen on http://127.0.0.1:8080/
```

`preview` runs the generator and all blocks in one process. To allow the demo
fault control in the preview, set `CP_CONTROL_TOKEN` to 16 characters or more
before you start it.

## Run it on Condense

1. Create the eight topics of a run in the Kafka dashboard. With the prefix
   `team` and the run `r1` they are `team_cp_r1_telemetry_raw`,
   `team_cp_r1_telemetry_clean`, `team_cp_r1_telemetry_rejected`,
   `team_cp_r1_trip_events`, `team_cp_r1_money_state`,
   `team_cp_r1_money_ledger`, `team_cp_r1_alerts` and `team_cp_r1_control`.
2. Create an application, open its editor, and bring this repository into the
   workspace.
3. Add the variables from [`condense/variables.json`](condense/variables.json)
   ("Add Variables", then "Upload JSON").
4. Publish the workspace three times: as an Output Connector with "Expose
   HTTPs Server" switched on, then as a Transform and as an Input Connector
   with it switched off.
5. Deploy five blocks. Each one gets its role in `CP_ROLE`: `dashboard` from
   the Output Connector, `engine`, `gate` and `trips` from the Transform, and
   `simulator` from the Input Connector, last.
6. Copy the `epoch` from the first log line of the simulator into its
   variable `CP_SIM_EPOCH`. From then on a simulator that starts again goes
   on at the right simulated time.

To update a running pipeline, start the engine again before the trip matcher.

### Variables

| Variable | Meaning |
|---|---|
| `CP_ROLE` | `simulator`, `gate`, `trips`, `engine` or `dashboard` |
| `CP_PREFIX` | Workspace prefix. Every topic and group starts with it and an underscore. A block refuses to start with a topic outside the prefix. |
| `CP_RUN` | Name of a demo run. A new value gives a fresh set of topics. |
| `CP_SIM_START`, `CP_SIM_SPEED` | Simulator: local start time of the simulated day, and how many times faster than real time it runs. |
| `CP_SIM_EPOCH` | Simulator: the real UTC time at which the run began, for example `2026-11-28T03:30:00Z`. Empty: the run begins when the block starts. |
| `CP_HTTP_PORT` | Dashboard: the port of the screen. |
| `CP_CONTROL_TOKEN` | Dashboard: 16 characters or more to allow demo faults. Empty: the fault route is closed. |
| `KAFKA_BOOTSTRAP_SERVERS`, `KAFKA_SECURITY_PROTOCOL`, `KAFKA_SASL_MECHANISM`, `KAFKA_SASL_USERNAME`, `KAFKA_SASL_PASSWORD` | Broker sign-in. A block refuses to start with a missing or placeholder password. |

No real address and no secret is in this repository. See
[`.env.example`](.env.example).

## The demo data

- The depot, the buses, the stops and the month-to-date figures are invented.
  They come from [`scenarios/demo-depot.toml`](scenarios/demo-depot.toml), which
  [`scripts/make_demo_scenario.py`](scripts/make_demo_scenario.py) writes.
- The same scenario always gives the same stream.
- Day 0 has a scripted fault: a blocked depot gate holds back 12 buses of two
  routes between 06:10 and 06:40. Nine start late. Three leave in time after
  the warning.
- Later days get late starts, slow trips, overspeed episodes and silent
  devices by a fixed rule from the trip id or the bus. The generator jumps
  over the night, so the screen is alive at any hour.
- On the screen, "Put a fault into the demo" holds back the next buses of a
  route. The pipeline is not told; it finds the late starts from the positions.

## How it is checked

```sh
uv run ruff check .
uv run mypy
uv run pytest
uv run python scripts/check_against_generator.py 3   # three simulated days against what the generator did
uv run python scripts/mutation_check.py              # one line of a rule is changed; a test must fail
scripts/smoke.sh <env-file> 60 <run>                 # four blocks against a real broker
```

- The tests cover each block alone, the blocks joined by an in-memory broker,
  whole simulated mornings, a second day, a new month and restarts.
- `check_against_generator.py` compares every late result with what the
  simulator really did. Over three simulated days no bus that was in time was
  called late, and no late bus was called on time.
- The pipeline runs on Condense. With six viewers at once, each one got one
  update a second.

## Limits

- Four rules of the contract are live. Trip frequency, the other indicators
  and the other infractions are not built.
- All data is synthetic. The packet layout is this project's own, in the
  style of AIS 140 devices. It is not a certified implementation.
- A packet comes every 10 seconds. When a deadline falls between two packets
  of a bus that is just leaving or arriving, the trip gets no result.
- Data availability is measured on location packets only. A minute in which
  no bus at all sent data is not measured. A device that stores packets and
  sends them later is still counted as silent.
- The big figures and the warnings of the screen are about start punctuality.
  The other rules are in the rules table.
- Each block runs as one instance. If one partition of a topic gives nothing,
  the clock of the trip matcher waits.
- The engine counts no trip twice as long as the first copy of a fact is
  still in its topic. If no money message is left in the topic, the engine
  starts again from the opening figures of the month.
- The memory of the blocks grows slowly with the simulated days.
- The screen has one mode (light) and one language.

## Licence

MIT. See [`LICENSE`](LICENSE).
