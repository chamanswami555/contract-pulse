# Architecture

Contract Pulse answers one question for a bus depot, all the time: **if the
month closed now, how much contract money would the depot lose, and which bus
causes the next loss?** It answers from the vehicle data stream alone.

This page describes how it is built, what it promises, and where the promise
ends. All data in the project is synthetic.

Words used on this page:

- **Condense** is the streaming platform the pipeline runs on. It is built on
  Apache Kafka. A program that runs on it is an *application*; a running copy
  of an application on the pipeline canvas is a *block*.
- An application is published as an **Input Connector** (it brings data in),
  a **Transform** (topic in, topic out) or an **Output Connector** (it takes
  data out).
- The **prefix** is the name of the workspace. Every topic and consumer group
  must start with it. A **run** is one set of topics of the demo.
- **Monthly Fees** is what the authority pays the operator for a month. The
  damages of the contract are a share of it.
- The **opening figures** are the counts of the month from before the stream
  began. In the demo they are synthetic and come from the scenario file.

## 1. The picture

![The pipeline: bus simulator, gate, trip matcher, contract engine and dashboard, joined by Kafka topics](architecture.png)

One late bus, block by block:

![The demo flow: bus simulator, gate, trip matcher, contract engine and dashboard, each with what it does to the packet of bus EB-048, and the three possible outcomes three minutes later](flow-demo.png)

The same flow as a text diagram:

```mermaid
flowchart LR
    SIM["bus simulator<br/>(Input Connector)"]
    GATE["gate<br/>(Transform)"]
    TRIPS["trip matcher<br/>(Transform)"]
    ENGINE["contract engine<br/>(Transform)"]
    DASH["dashboard<br/>(Output Connector)"]
    BAD[("telemetry_rejected")]
    SCREEN(["screen in a browser"])

    SIM -->|telemetry_raw| GATE
    GATE -->|telemetry_clean| TRIPS
    GATE --> BAD
    TRIPS -->|trip_events| ENGINE
    ENGINE -->|money_state| DASH
    ENGINE -->|money_ledger| DASH
    ENGINE -->|alerts| DASH
    GATE -->|telemetry_clean| DASH
    TRIPS -->|trip_events| DASH
    ENGINE -.->|reads its own money_state<br/>at a start| ENGINE
    DASH -->|control| SIM
    DASH --> SCREEN
```

Each box is one block. The blocks share no memory and no database. They talk
only through Kafka topics. All five run the same container image; the variable
`CP_ROLE` chooses the role.

## 2. The five blocks

| Block | Reads | Writes | Keeps in memory |
|---|---|---|---|
| Bus simulator | `control` | `telemetry_raw` | the timetable of the fleet and the faults put in by hand |
| Gate | `telemetry_raw` | `telemetry_clean`, `telemetry_rejected` | the last 512 packet ids of each device; the newest time of the fleet |
| Trip matcher | `telemetry_clean` | `trip_events` | for each bus: its planned trips, its last packet time, its last silences |
| Contract engine | `trip_events`, and `money_state` at a start | `money_state`, `money_ledger`, `alerts` | the counts of the month for each rule; the ids of the facts it has counted |
| Dashboard | `trip_events`, `money_state`, `money_ledger`, `alerts`, `telemetry_clean` | `control` | one picture of the depot |

What each block does:

- **Bus simulator.** Makes the location packets of 100 synthetic buses that
  follow a deployment plan (the timetable). A fault changes what a bus does:
  it leaves late, drives slowly, drives too fast, or its device goes silent.
  The simulator never writes a result. The pipeline must find every fault
  from the positions.
- **Gate.** Trusts nothing. It checks the frame, the checksum, the ranges of
  the fields, that the device is known, and that the packet is not a repeat.
  It also holds back a packet whose time is more than 10 minutes ahead of the
  newest time of the fleet, until three devices report such a time: one
  device with a wrong clock cannot move the time of the stream. A bad packet
  goes to `telemetry_rejected` with a reason code.
- **Trip matcher.** Turns positions into facts about planned trips: the trip
  started in time or late, the bus is at risk of a late start, the trip
  arrived in time or late, the bus stayed above the speed limit. It also
  counts how much of the fleet's data arrived.
- **Contract engine.** Applies the contract file to the facts. It writes the
  state of each rule, one ledger entry for every change of money (with the
  clause and the cause), and alerts for people.
- **Dashboard.** Folds the topics into one picture and serves the screen. The
  block serves plain HTTP inside the platform; the platform's ingress adds
  HTTPS. The screen can put a fault into the demo through the `control`
  topic. That route needs a token.

## 3. The topics and the messages

A run of the demo has eight topics. Their names are
`<prefix>_cp_<run>_<name>`. On the event cluster each has two partitions.

| Topic | Key | What is in it |
|---|---|---|
| `telemetry_raw` | device IMEI | one text line for each location packet, with a checksum |
| `telemetry_clean` | device IMEI | `position`: a packet that passed the gate |
| `telemetry_rejected` | device IMEI | `rejected`: a packet that did not pass, with the reason |
| `trip_events` | trip id, or depot id | `trip_event`: a fact about one trip. `data_window`: the data count of five minutes |
| `money_state` | depot, month and rule | `kpi_state`: the state of one rule. `money_summary`: all rules and the total |
| `money_ledger` | depot id | `ledger_entry`: one change of money, with the clause and the cause |
| `alerts` | depot id | `alert`: a warning with a deadline, a loss, or a start in time after a warning |
| `control` | one fixed key | a fault for the demo, from the screen to the simulator |

A clean packet keeps the key of its raw packet. So it stays in the same
partition number, and each partition of the clean topic keeps the time order
of the raw one.

Every message of the pipeline is a JSON object with a schema version, a type
and an id (the raw packets are text lines; the control command is a small
JSON object with no id). The id is made from what the message is about, never
from a clock or a counter of the process. So a block that writes a message a
second time writes the same id:

| Message | Id |
|---|---|
| `position` | device IMEI, packet time, packet sequence number |
| `trip_event` | trip id and kind, for example `20261204-R3-EB-048-07:start_result` |
| `data_window` | depot and the start time of the window |
| `kpi_state` | depot, month, rule, and the count of trips in it |
| `ledger_entry`, `alert` | the id of the fact that caused it, plus `:ledger`, `:alert` or `:saved` |
| `money_summary` | depot, month, and the counts of every rule |

A money summary from the running pipeline (the four rule rows are cut out):

```json
{
  "v": 1,
  "type": "money_summary",
  "event_id": "D1:2026-12:summary:6494:121:6414:358700",
  "depot_id": "D1",
  "month": "2026-12",
  "as_of_ms": 1796397000000,
  "monthly_fees_paise": 3300000000,
  "total_paise": 154498337,
  "best_total_paise": 36300000,
  "items": ["... one row for each rule ..."],
  "counters": {"data_expected": 358700, "data_received": 355112, "overspeed": 121},
  "source_offsets": {"0": 29176, "1": 26247}
}
```

`counters` and `source_offsets` are the memory of the engine: the counts of
the month, and how far it had read each partition of `trip_events` when it
wrote this message.

## 4. Time

**Event time.** Every decision uses the time inside the packets, not the
clock of the machine.

**Time order across partitions.** The input topic has two partitions. A
reader that catches up can be far ahead in one and behind in the other. The
trip matcher therefore holds a position back until every partition has
reached its time, and then uses the positions in time order. Two readings of
the same topic give the same facts in the same order, however the partitions
were mixed. This holds when each partition is in time order. A packet that
comes late inside its own partition is used when it comes.

**The watermark.** Some decisions need silence: "the bus has still not
left". Such a decision is taken when the stream has passed the deadline. The
watermark is the moment the stream has reached, minus 30 seconds for packets
that come a little late.

**Two kinds of timer.** A warning is advice, so it is sent at once. A result
is final, so it waits for the watermark.

## 5. The rules that keep the money right

**A late result needs proof.** The matcher calls a start late in two cases
only: the bus was seen at its first stop after the deadline, or the deadline
has passed, the bus was heard without a silence, and it was never seen
leaving. An arrival is late only if the bus was seen on the road after the
deadline. If the deadline falls between two packets of a bus that is just
leaving or arriving, nobody can say on which side it was: the trip gets no
result.

**No data is not a late bus.** The matcher records every silence of a bus
that is longer than one minute. If a silence touches the moment that
matters, the trip gets no warning and no result. A warned bus that goes
silent gets the note "no data", and the warning is closed. Being in time
needs one packet as proof; being late needs the whole story. Silence is
charged by its own rule, data availability, and only there.

**Safe to repeat.** Every block can deliver a message more than once, and
every reader is built for that:

- The gate writes its outputs, waits until the broker has them, and only
  then saves its position in the input topic. After a crash it reads some
  packets again. Its memory of packet ids is empty then, so those packets
  pass a second time. A position that comes twice tells the trip matcher
  nothing new.
- The trip matcher and the engine save no position. Section 6 says what they
  do at a start.
- The engine keeps the id of every fact it has counted, and drops a fact
  whose id it knows. The dashboard does the same for what it shows.

**One function for the money.** The damages of start and arrival punctuality
together are one function with the cap in it. Every change that the engine
reports, in the ledger and in the alerts, is a difference of two values of
that function. So the ledger cannot move when the total does not.

**Exact money.** In the pipeline a percentage is a fraction of two whole
numbers and money is whole paise (1 rupee is 100 paise). Each rule is rounded
once, half up, and the rounded amounts are added. The screen only formats
paise for display.

## 6. Starting again

Each block must be able to stop and start at any time, and in any order.

- **Simulator.** Its simulated clock is a pure function of the real time
  since the run began, the speed and the timetable. With `CP_SIM_EPOCH` set
  (the real start time of the run), a simulator that starts again goes on at
  the right simulated time. Without it, it begins the first day again.
- **Gate.** It goes on at its saved position in the topic.
- **Trip matcher.** At a start it reads its input topic again from the first
  message that is kept, and builds its memory again. On the way it writes
  the same facts a second time, with the same ids, in the same order.
- **Engine.** At a start it first reads `money_state` to the end the topic
  has at that moment. If it cannot reach the end, it does not start: to
  begin from the opening figures by mistake would lose the month without a
  word. It takes the newest counts, then reads `trip_events` from the first
  kept message. A fact at or before the saved position is not counted again,
  but its id is kept, so the engine also knows it when the trip matcher
  writes it once more.
- **Dashboard.** It keeps nothing. It builds the picture from what the
  topics still hold.

What each block can lose or repeat:

| Block stops and starts | Repeated | Lost |
|---|---|---|
| Simulator | nothing | the packets of the time it was down; the demo faults put in by hand |
| Gate | the packets since its last saved position (the trip matcher ignores the copies) | nothing |
| Trip matcher | every fact of the kept input (the engine drops them by id) | the trips in progress, if their packets have left the topic |
| Engine | nothing, as long as the first copy of each fact is still in the topic | a ledger entry or an alert, if it stops between two messages of one fact |
| Dashboard | nothing | what has left the topics is no longer in the day's lists |

The restore of the engine, with a simulator that goes on and a trip matcher
that writes its facts again, is rehearsed in the test
`test_a_restart_of_every_block_counts_no_trip_twice`. The same was done on
the running pipeline (section 9).

## 7. The contract is data

The rules live in [`contracts/ebus-gcc.toml`](../contracts/ebus-gcc.toml).
The rule shapes and clause numbers follow a public tender, the Gross Cost
Contract for electric buses of the PM E-DRIVE scheme. The money values are
synthetic.

| Rule | Clause | Found by the trip matcher as | Charged by the engine as |
|---|---|---|---|
| Start punctuality | 20.4 | the bus left its first stop within 5 minutes of the plan, or was still there after them | 1% of the Monthly Fees for each 1% below 90% |
| Arrival punctuality | 20.4 | the bus reached its last stop within 10% of the trip time (15 minutes at most), or was still on the road after it | 1% of the Monthly Fees for each 1% below 80% |
| Overspeeding | Schedule S, Table E | a bus on a trip stayed above the limit for 20 seconds | Rs 3,000 for each event, no cap |
| Data availability | Schedule S, part 3 | of the minutes with a live stream, the bus-minutes with at least one valid packet | 1% of the Monthly Fees when the month is below 98%, no cap |

Start and arrival punctuality together stop at 10% of the Monthly Fees, the
cap for all indicators.

Three points of the text need a reading. The contract file states the one
the engine takes:

- The clause says "for every 1% reduction" and does not say what a part of a
  percent costs. The file has a switch: `step_mode` is `pro_rata` or
  `full_percent`.
- Start and arrival punctuality are each charged, under the one cap. If the
  Authority finds that the late arrivals are a direct result of the late
  starts, it charges only one of the two. That is a finding of the
  Authority, not a fact in the stream. The screen says how much it would
  take off.
- Schedule S does not say how data availability is measured. This project
  counts bus-minutes: of the minutes in which the stream was alive, the
  share in which a bus sent at least one valid packet.

The demo data comes from
[`scenarios/demo-depot.toml`](../scenarios/demo-depot.toml), which
[`scripts/make_demo_scenario.py`](../scripts/make_demo_scenario.py) writes.
The same scenario always gives the same stream. Day 0 has a scripted fault:
a blocked depot gate holds back 12 buses of two routes between 06:10 and
06:40. Later days get late starts, slow trips, overspeed episodes and silent
devices by a fixed rule from the trip id or the bus.

## 8. Security

| Surface | Who can reach it | Guard |
|---|---|---|
| The screen and its read routes | anyone with the link | synthetic data only; a Content Security Policy that names the one style and the one script by their hash; no cookies |
| The fault route (`POST /api/fault`) | anyone with the link | a token of 16 characters or more, compared in constant time; closed when no token is set; the size of the body is checked before it is read; each field is checked; one command in two seconds |
| The topics | the Kafka user of the workspace | every topic and group must start with the workspace prefix; a block refuses to start otherwise |
| The broker connection | the network of the platform | the event cluster asks for SASL with SCRAM-SHA-512 and gives no TLS, so the data is not encrypted on that path; the setting is a variable, and `SASL_SSL` is supported |
| The secrets | the platform | the Kafka password and the token are platform variables of type Password; a block refuses a missing or placeholder password; no secret and no real address is in the repository |

Input is untrusted at every step: the gate checks each raw packet, and every
later block skips a message that is not of the kind it expects.

## 9. How it is checked

In the repository, for anyone to run again:

- `uv run pytest`: each block alone, the blocks joined by an in-memory
  broker, whole simulated mornings, a second day, a new month, and restarts.
- `uv run python scripts/check_against_generator.py 3`: three simulated days
  against what the simulator really did. Result on 28 November 2026: no bus
  that was in time was called late, and no late bus was called on time. On
  the second and third day 18 to 24 of 1,640 starts get no result (a silent
  device, or a deadline between two packets).
- `uv run python scripts/mutation_check.py`: a list of 73 small wrong changes
  to the rules (a boundary moved, a cap dropped, a guard removed). For each
  one a test must fail. Result on 28 November 2026: a test failed for each.

On the running pipeline, measured from outside on 28 November 2026 (version
0.4.0 on all five blocks):

- The simulator writes about 100 packets a second. The newest position in
  the picture of the dashboard was 1.0 to 1.3 seconds old (eight samples,
  through all blocks).
- Six viewers at once each got one update a second (20 in 20 seconds), and a
  request for the whole picture took 0.6 seconds meanwhile. A viewer gets
  about 8 KB a second.
- The engine was started again: the trips of the month went on from 5,463 to
  5,516, not back to the opening figure.
- The trip matcher was started again after the engine: it read about 3.4
  million packets again in about 10 minutes and wrote about 24,000 old facts
  again. The engine counted none of them: the trips of the month stayed at
  5,625 during that time and went on to 5,881 after it.
- The simulator was started again: the simulated time went on.
- A fault was put in from the screen (route R3, three buses): the three
  buses came up at risk and then as late starts.
- Memory, read by the assistant of the platform on 29 November 2026 at 11:45
  and again at 16:40: trip matcher 654 MiB both times, contract engine 181
  MiB both times, gate 37 and 36 MiB, dashboard 94 and 95 MiB. So the blocks
  did not grow in five hours (50 simulated hours). In a local run the trip
  matcher keeps 1,640 more trip records for each simulated day.

## 10. Limits

- Four rules of the contract are priced. Trip frequency (clause 20.5) is
  measured and shown, and not charged: the trip matcher writes a fact when
  a bus is seen at the last stop of its trip, the engine counts a trip of
  the plan 30 minutes after its planned arrival, and the money of the other
  rules does not change with it (a test holds this). The count begins when
  the engine first runs with the rule, not at the start of the month. The
  other indicators and the other infractions are not built.
- The depot, the fleet and the month are synthetic. The packet layout is
  this project's own, in the style of AIS 140 devices. It is not a certified
  implementation.
- **Device time.** A device that has no network can store its packets and
  send them later. The pipeline does not give credit for that: a packet that
  is older than the newest one of its bus is ignored by the trip matcher,
  and a packet behind a closed data window is not counted. Such a device is
  still counted as silent.
- **One instance.** Each block runs once. The trip matcher and the engine
  keep their state in the memory of the process and read every partition
  themselves; a second copy of one of them would count twice.
- **A quiet partition.** The clock of the trip matcher moves only when every
  partition delivers. If one partition gives nothing, or the stream stops,
  open deadlines and data windows wait. There is no timeout.
- **Counted twice, in one case.** The engine knows the facts it has counted
  from their first copies in the topic. If the trip matcher writes its facts
  again after those first copies have left the topic, and the engine has
  been started in between, old trips are counted again.
- **Between two messages.** The engine writes to three topics without a
  transaction. If it stops after the state of a rule is written and before
  the ledger entry or the alert of the same fact, that entry is lost.
- **Memory.** The ids of counted facts and the states of old trips are kept
  for the life of the process. They grow slowly with the simulated days.
- Data availability is measured on location packets only. A minute in which
  no bus at all sent data is not measured.
- A packet that arrives after a result is final gives no correction.
- At the start of a month the percentages move a lot, because few trips are
  counted yet.
