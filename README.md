# Contract Pulse

**A live money meter for the contract of a bus depot.**

Built for Configure 2026, the mobility hackathon on Condense.
Live demo (synthetic data): <https://app.condense.io/80096560-283e-4ff4-b270-d96c867025a6>

![The Contract Pulse screen: the money at risk, four contract rules, and two buses at risk with a countdown](docs/screen.png)

## The problem

A city gives its bus service to a private company. The company is paid for
each kilometre. The contract has rules, and each rule has money on it.

One rule: 90% of the trips of a month must start on time. Every 1% below that
costs 1% of the monthly fees. For a depot of 100 buses in our demo contract,
1% is Rs 3.3 lakh.

Every bus sends its position every few seconds. The city counts the late
buses from this data and cuts the money from the bill of the month.

The company sees the cut when the bill comes. Then nobody can change it. But
the data knew it at the minute the bus was late.

## What Contract Pulse does

It reads the same stream of positions, live, and shows the money while there
is still time to act:

- how much the depot would lose if the month closed now,
- which bus is about to cause the next loss, with a countdown,
- the clause and the cause behind every rupee.

Think of a taxi meter. You see the fare while you ride, not in a bill at the
end of the month. Contract Pulse is that meter for contract penalties.

## For example

Bus EB-048 must leave its first stop at 16:45. The contract gives 5 minutes
of relaxation, so the deadline is 16:50.

**Before.** The bus is still at the stop at 16:50. Nobody in the control room
sees it. It leaves at 16:52. Weeks later the bill says: punctuality below
90%, money deducted.

**With Contract Pulse.** At 16:47 the screen says: bus EB-048 has not left,
3 minutes to the deadline, Rs 5,400 if it is late. The depot gets the bus
out, or sends the standby bus.

- The bus leaves at 16:48: the screen shows the money that was kept.
- The bus is still there at 16:50: the trip is in the list as a late start,
  with clause 20.4 and its price.
- The bus sent no data at 16:50: no result. A silent device is not a late bus.

One late start does not always cost the same. Early in a month few trips are
counted, so one trip weighs more.

## How it is built: five parts

![The demo flow: bus simulator, gate, trip matcher, contract engine and dashboard, each with what it does to the packet of bus EB-048, and the three possible outcomes three minutes later](docs/flow-demo.png)

**One, the bus simulator.** 100 demo buses follow a timetable. Each bus
sends a location packet every 10 seconds. It only says where the bus is. It
never says that a bus is late.

**Two, the gate.** A guard at the door. It checks every packet: the frame,
the checksum, the device, the time. Bad packets stop here.

**Three, the trip matcher.** It holds the timetable. It compares where a bus
is with where the plan says it must be, and writes facts: started, at risk,
arrived, too fast.

**Four, the contract engine.** It holds the contract. It keeps the count of
the month and puts a price on every fact.

**Five, the dashboard.** It shows the money, the buses at risk and the list
of every rupee on a public link.

The buses send the data. Kafka on [Condense](https://www.condense.io/)
carries it from block to block. Python does the checks and the money. One
file, [`contracts/ebus-gcc.toml`](contracts/ebus-gcc.toml), holds the
contract; another contract is another file.

Four rules keep the figures safe to trust:

1. A bus is called late only with proof: it was seen at its stop after the
   deadline.
2. No data is not a late bus. Silence is charged by its own rule, and only
   there.
3. Money is counted in whole paise, never in a float.
4. A block that starts again counts no trip twice.

## How a real depot would use it

The public tender asks for a tracking unit on every bus (AIS 140) and for its
live data. So a real depot has the stream already.

![The real-life flow: the tracking unit on each bus sends packets to the operator's telematics server; an input connector on Condense reads that stream; the gate, the trip matcher, the contract engine and the dashboard are the same as in the demo; the depot adds its deployment plan and its contract; the control room and the contract team use the screen](docs/flow-real.png)

The depot brings three things:

1. **An input connector** that reads the packets of its own devices into a
   Kafka topic. It takes the place of the simulator.
2. **Its deployment plan**: buses, routes, stops and start times.
3. **The values of its contract** in the contract file. No code changes.

The gate, the trip matcher, the contract engine and the dashboard stay the
same. Not ready for a real depot: the connector for a real device format,
the other rules of the contract, and tests on real data.

## The rules that are live

The rules are from a public tender: the Gross Cost Contract for electric
buses of the PM E-DRIVE scheme (Article 20 and Schedule S). The money values
in the demo are synthetic.

| Rule | What the contract says | How the stream shows it |
|---|---|---|
| Start punctuality, clause 20.4 | 90% of trips must start on time, with 5 minutes of relaxation. Every 1% below costs 1% of the Monthly Fees. | The bus is still at its first stop after the deadline. |
| Arrival punctuality, clause 20.4 | 80% of trips must arrive on time. The relaxation is 10% of the trip time, 15 minutes at most. Every 1% below costs 1% of the Monthly Fees. | The bus is still on the road after the deadline. |
| Overspeeding, Schedule S, Table E | Rs 3,000 for each event, with no cap. | A bus on a trip stays above the limit for 20 seconds. |
| Data availability, Schedule S, part 3 | Below 98% for the fleet in a month: 1% of the Monthly Fees is deducted. | Minutes in which a bus sent no valid packet. |

Three points of the tender text need a reading (a part of a percent; start
and arrival both below their level; how data availability is measured). The
contract file and [`docs/architecture.md`](docs/architecture.md) say which
reading the engine takes, in section 7.

## How it was tested

- 215 automatic tests: each block alone, the five blocks together, whole
  simulated mornings, a new month, and blocks that start again.
- 73 small wrong changes were put into the rules, one at a time. A test
  failed for each of them.
- Three simulated days were compared with what the simulator really did. No
  bus that was in time was called late, and no late bus was called on time.
- It runs live on Condense. It was updated two times while it ran, and no
  trip was counted twice. With six viewers at once, each one got one update a
  second.

In technical words: Python 3.12; five blocks on Condense (one Input
Connector, three Transforms, one Output Connector) from one container image;
eight Kafka topics and no database; event-time processing with a watermark;
a Starlette screen over server-sent events; pytest, Ruff and mypy.

## Links

1. The live screen: <https://app.condense.io/80096560-283e-4ff4-b270-d96c867025a6>
2. The full design: [`docs/architecture.md`](docs/architecture.md)
3. The contract as data: [`contracts/ebus-gcc.toml`](contracts/ebus-gcc.toml)
4. Steps for Condense and all variables: [`docs/run-on-condense.md`](docs/run-on-condense.md)

## How to try it

You need [uv](https://docs.astral.sh/uv/). No broker and no account is needed.

Step 1, get the code and its packages:

```sh
git clone https://github.com/chamanswami555/contract-pulse.git
cd contract-pulse
uv sync
```

Step 2, run the tests:

```sh
uv run pytest
```

Step 3, open the screen on <http://127.0.0.1:8080/>:

```sh
uv run contract-pulse preview
```

`preview` runs the simulator and all blocks in one process. On the first
morning a blocked depot gate holds back 12 buses: nine start late, and three
leave in time after the warning.

More checks:

```sh
uv run python scripts/check_against_generator.py 3   # three simulated days against what the simulator did
uv run python scripts/mutation_check.py              # one line of a rule is changed; a test must fail
```

## Limits

- All data is synthetic: the depot, the buses, the month and the money.
- Four rules are live. The other rules of the contract are not built.
- The packet layout is this project's own, in the style of AIS 140 devices.
- Each block runs as one instance.
- The other limits are in [`docs/architecture.md`](docs/architecture.md),
  section 10.

## Licence

MIT. See [`LICENSE`](LICENSE).
