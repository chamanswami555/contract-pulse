# Architecture

Contract Pulse answers one question for a bus depot, all the time: **if the
month closed now, how much contract money would the depot lose, and which bus
causes the next loss?** It answers from the vehicle data stream alone.

This page describes how. All data in the project is synthetic.

## 1. The picture

![The pipeline: bus simulator, gate, trip matcher, contract engine and dashboard, joined by Kafka topics](architecture.png)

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

Each box is one application on Condense. The boxes share no memory and no
database. They talk only through Kafka topics. All five run the same container
image; the variable `CP_ROLE` chooses the role.

## 2. The five blocks

| Block | Reads | Writes | Keeps in memory | After a restart |
|---|---|---|---|---|
| Bus simulator | `control` | `telemetry_raw` | the timetable of the fleet and the faults put in by hand | goes on at the right simulated time (see section 6) |
| Gate | `telemetry_raw` | `telemetry_clean`, `telemetry_rejected` | the last 512 packet ids of each device | goes on at its saved position in the topic |
| Trip matcher | `telemetry_clean` | `trip_events` | for each bus: its next planned trip, its last packet time, its last silences | reads its input topic again and builds its memory again |
| Contract engine | `trip_events`, and `money_state` at a start | `money_state`, `money_ledger`, `alerts` | the counts of the month for each rule | reads its counts back from `money_state` |
| Dashboard | the five output topics | `control` | one picture of the depot | builds the picture again from the topics |

What each block does:

- **Bus simulator.** Makes the location packets of 100 synthetic buses that
  follow a deployment plan (the timetable). A fault changes what a bus does:
  it leaves late, drives slowly, drives too fast, or its device goes silent.
  The simulator never writes a result. The pipeline must find every fault
  from the positions.
- **Gate.** Trusts nothing. It checks the frame, the checksum, the ranges of
  the fields, that the device is known, and that the packet is not a repeat.
  A bad packet goes to `telemetry_rejected` with a reason code.
- **Trip matcher.** Turns positions into facts about planned trips: the trip
  started in time or late, the bus is at risk of a late start, the trip
  arrived in time or late, the bus stayed above the speed limit. It also
  counts how much of the fleet's data arrived.
- **Contract engine.** Applies the contract file to the facts. It writes the
  state of each rule, one ledger entry for every change of money (with the
  clause and the cause), and alerts for people.
- **Dashboard.** Folds the output topics into one picture and serves the
  screen over HTTPS. The screen can put a fault into the demo through the
  `control` topic. That route needs a token.

## 3. The topics

A run of the demo has eight topics. Their names are
`<prefix>_cp_<run>_<name>`. Every message is a JSON object with a schema
version, a type and an id (the raw packets are text lines).

| Topic | Key | What is in it |
|---|---|---|
| `telemetry_raw` | device IMEI | one text line for each location packet, with a checksum |
| `telemetry_clean` | bus id | `position`: a packet that passed the gate |
| `telemetry_rejected` | device IMEI | `rejected`: a packet that did not pass, with the reason |
| `trip_events` | trip id, or depot id | `trip_event`: a fact about one trip. `data_window`: the data count of five minutes |
| `money_state` | depot, month and rule | `kpi_state`: the state of one rule. `money_summary`: all rules and the total |
| `money_ledger` | depot id | `ledger_entry`: one change of money, with the clause and the cause |
| `alerts` | depot id | `alert`: a warning with a deadline, a loss, or a saved start |
| `control` | one fixed key | a fault for the demo, from the screen to the simulator |

All facts about one trip have the same key, so they stay in order.

## 4. Time

**Event time.** Every decision uses the time inside the packets, not the
clock of the machine. So the same stream gives the same answers at any speed:
live, ten times faster, or read again after a restart.

**The watermark.** Some decisions need silence: "the bus has still not left".
Such a decision is taken when the stream has passed the deadline. The
watermark is the moment the stream has reached: the newest packet time, minus
30 seconds for packets that come a little late.

**Lanes.** The input topic has more than one partition. A reader that catches
up can be far ahead in one partition and behind in the other. If the matcher
used the newest time of any partition, it would call a bus of the slower
partition late. So the stream has "reached" a moment only when every
partition (lane) has reached it.

**Two kinds of timer.** A warning is advice, so it is sent at once, on the
newest time. A result is final, so it waits for the watermark.

## 5. The rules that keep the money right

**No data is not a late bus.** A late result needs unbroken data. The matcher
records every silence of a bus that is longer than one minute. If a silence
touches the moment that matters, nobody saw what the bus did, and the trip
gets no warning and no result. Three cases:

- The stream began after the planned start of a trip: no result.
- A bus was silent at its start deadline: no result. If it had a warning,
  the warning is closed with the note "no data".
- A bus is seen leaving, or arriving, before the deadline: on time, whatever
  came before. Being in time needs one packet as proof. Being late needs the
  whole story.

Silence is charged by its own rule, data availability, and only there.

**At least once, and safe to repeat.** A block writes its outputs and waits
until the broker has them. Only then it saves its position in the input
topic. After a crash it reads some messages a second time. That is safe:
every message has an id that is the same on a repeat. The gate, the engine
and the dashboard drop an id they have seen, and a position that comes a
second time tells the trip matcher nothing new.

**Exact money.** A percentage is a fraction of two whole numbers. Money is
whole paise (1 rupee is 100 paise). No money figure passes through a float.
Rounding is done once, at the end, half up.

## 6. Restarts on a cluster that forgets

The shared cluster keeps a message for 30 minutes. A month of trips cannot be
read again from the start. Each block has an answer:

- **Engine.** Every money message carries the counts of the month and the
  position of the engine in its input topic. At a start the engine reads
  `money_state`, takes the newest counts, and skips every input message at or
  before the saved position. No trip is counted twice. If the engine was down
  for longer than 30 minutes, it starts from the opening figures of the month.
- **Simulator.** Its simulated clock is a pure function of the real time
  since the run began (`CP_SIM_EPOCH`), the speed, and the timetable. A
  simulator that starts again goes on at the right simulated time. It does
  not begin the first day again.
- **Trip matcher.** It saves no position. At a start it reads its input
  topic again from the first message that is kept, and builds its memory
  again. On the way it writes the same facts a second time, with the same
  ids. The engine drops them: it keeps the ids of the facts it has counted,
  also over its own restart.
- **Gate.** It goes on at its saved position in the topic.
- **Dashboard.** It keeps nothing. It builds the picture from the topics.

A restart of all five blocks at once is rehearsed in the test suite
(`test_a_restart_of_every_block_counts_no_trip_twice`).

## 7. The contract is data

The rules live in [`contracts/ebus-gcc.toml`](../contracts/ebus-gcc.toml).
The rule shapes and clause numbers follow a public tender, the Gross Cost
Contract for electric buses of the PM E-DRIVE scheme. The money values are
synthetic.

| Rule | Clause | Found by the trip matcher as | Charged by the engine as |
|---|---|---|---|
| Start punctuality | 20.4 | the bus left its first stop within 5 minutes of the plan, or not | 1% of the Monthly Fees for each 1% below 90% |
| Arrival punctuality | 20.4 | the bus reached its last stop within 10% of the trip time (15 minutes at most), or not | 1% of the Monthly Fees for each 1% below 80% |
| Overspeeding | Schedule S, Table E | a bus on a trip stayed above the limit for 20 seconds | Rs 3,000 for each event, no cap |
| Data availability | Schedule S, part 3 | of the minutes with a live stream, the bus-minutes with at least one valid packet | 1% of the Monthly Fees when the month is below 98%, no cap |

Start and arrival punctuality together stop at 10% of the Monthly Fees, the
cap for all indicators. Where the text needs a reading (a part of a percent,
start and arrival both below their level, how availability is measured), the
contract file and the [README](../README.md) say which reading the engine
takes.

## 8. Security

| Surface | Who can reach it | Guard |
|---|---|---|
| The screen and its read routes | anyone with the link | synthetic data only; strict Content Security Policy; no cookies |
| The fault route (`POST /api/fault`) | anyone with the link | a token of 16 characters or more, compared in constant time; closed when no token is set; the body is bounded and checked |
| The topics | the Kafka user of the workspace | every topic and group must start with the workspace prefix; a block refuses to start otherwise |
| The secrets | the platform | the Kafka password and the token are platform variables of type Password; a block refuses a missing or placeholder password; no secret and no real address is in the repository |

Input is untrusted at every step: the gate checks each raw packet, and every
later block skips a message that is not of the kind it expects.

## 9. How it is checked

- The test suite covers each block alone, the blocks joined by an in-memory
  broker, whole simulated mornings, a second day, a new month and restarts.
- Each new rule was checked by mutation: one line of the rule is changed, and
  a test must fail. A change that no test saw led to a new test.
- The results are compared with what the simulator really did. Over three
  simulated days no bus that was in time was called late, apart from two or
  three trips a day that left a few seconds before the deadline and were seen
  beyond the stop a few seconds after it. That is the precision of one packet
  every 10 seconds.
- The pipeline runs on Condense as five blocks, and the screen is served from
  there.

## 10. Limits

- Four rules of the contract are live. Trip frequency, the other indicators
  and the other infractions are not built.
- The depot, the fleet and the month are synthetic. The packet layout is this
  project's own, in the style of AIS 140 devices. It is not a certified
  implementation.
- Data availability is measured on location packets only.
- A packet that arrives after a result is final gives no correction.
- If the trip matcher starts again after its input has left the topic, the
  trips that were in progress get no result.
- At the start of a month the percentages move a lot, because few trips are
  counted yet.
