# Contract Pulse

**A live money meter for the contract of a bus depot.**

Built for Configure 2026, the mobility hackathon on Condense.
Live demo (synthetic data): <https://app.condense.io/80096560-283e-4ff4-b270-d96c867025a6>
Demo video (under 5 minutes): <https://youtu.be/7qs1slFKj-A>

![Contract Pulse at a glance. On the bus: a telematics unit sends bus id, place, speed and time every 10 seconds. On Condense: five blocks of our own code, joined by Kafka topics, with the timetable and the contract file of the depot. In the depot: a live screen with the bus that has not left, the time to the deadline and the money](docs/overview.png)

## The problem

A city gives its bus service to a private company and pays it for each
kilometre. The contract has rules, and each rule has money on it. One rule:
90% of the trips of a month must start on time, and every 1% below that costs
1% of the monthly fees. In our demo contract for 100 buses, 1% is Rs 3.3 lakh.

Every bus sends its position every few seconds. The city counts the late
buses from this data and cuts the money from the bill of the month. The
company sees the cut when the bill comes. Then nobody can change it.

And the bill is one number. A bus is late for many reasons: the driver did
not come, the mechanic or the electrician did not finish a repair, a tyre was
not fitted, the bus was not cleaned. Weeks later nobody can say which bus,
which route, and which of these reasons lost the money.

## What Contract Pulse does

It reads the same stream of positions, live, and shows the money while there
is still time to act: how much the depot would lose if the month closed now,
which bus is about to cause the next loss, and the clause behind every rupee.

So the depot can act, not only look. It gets the bus out, or sends the standby
bus, and the money is kept. And it asks why at that minute, when the answer
is still there: the driver, the mechanic, the electrician, the tyre, the
cleaning.

Think of a taxi meter. You see the fare while you ride, not in a bill at the
end of the month. Contract Pulse is that meter for contract penalties.

## For example

Bus EB-048 must leave at 16:45. The contract gives 5 minutes, so the deadline
is 16:50.

- **Before.** The bus is still at its stop at 16:50. Nobody sees it. Weeks
  later the bill shows a cut.
- **With Contract Pulse.** At 16:47 the screen says: bus EB-048 has not left,
  3 minutes to the deadline, Rs 5,400 if it is late. The depot gets the bus
  out, or sends the standby bus. If it leaves in time, the screen shows the
  money that was kept.

![The Contract Pulse screen: the money at risk, five lines of the contract, and three buses at risk with a countdown. A screenshot of the running pipeline](docs/screen.png)

## A real contract

The rules are not invented. They are from a public tender of CESL: the Gross
Cost Contract for electric buses of the PM E-DRIVE scheme. That one tender
covers 6,230 buses in five cities: Pune, Mumbai, Ahmedabad, Hyderabad and
Delhi. Its draft agreement has one Article 20 for all of them:

| The tender says | Contract Pulse |
|---|---|
| 90% of trips start on time, or 1% of the fees for every 1% below | counts each start, live |
| 80% of trips arrive on time, or the same damages | counts each arrival, live |
| Rs 3,000 for each overspeeding event | finds each event, live |
| 1% of the fees when less than 98% of the data arrives | counts the silent minutes, live |
| 94% of the scheduled trips are completed | counts the trips seen at their last stop, live; measured, not charged yet |

An operator in any of these cities puts the values of its agreement into
the contract file and sees this money while the buses run. Only the rule
shapes are from the tender; every figure on the screen is synthetic.

## How it is built

The buses send the data. Kafka on [Condense](https://www.condense.io/)
carries it through five blocks. Python does the checks and the money. One
file, [`contracts/ebus-gcc.toml`](contracts/ebus-gcc.toml), holds the
contract: four rules of a public bus tender with their money, and a fifth
that is measured and not charged yet, each with its clause number.

A sixth block is the Data Simulator from the Condense Library. It plays a
device of another make that sends its own messages into the same topic. The
gate refuses each one with a reason, and the screen counts them.

The figures are safe to trust: a bus is called late only with proof in the
data, a silent device is never a late bus, and a block that starts again
counts no trip twice.

## Try it

You need [uv](https://docs.astral.sh/uv/). No broker and no account is needed.

```sh
git clone https://github.com/chamanswami555/contract-pulse.git
cd contract-pulse
uv sync
uv run pytest                    # 230 tests
uv run contract-pulse preview    # the screen on http://127.0.0.1:8080/
```

## How it was tested

- Built inside the 48 hours of the hackathon: the first commit is from 28
  November 2026, 01:27 IST.
- 230 automatic tests, from one block alone to whole simulated days. One of them runs the script of the screen.
- 73 small wrong changes were put into the rules, one at a time. A test
  failed for each of them.
- It runs live on Condense. It was updated two times while it ran, and no
  trip was counted twice.

## What comes next

Not built, but the same stream can carry it. From the same public tender:
the money of trip frequency (1% of the fees for every 1% below 94%; the
indicator itself is measured today), bus availability at the start of a
shift (95%), trips that are not in
the schedule, the warning on the phone of the depot manager, the cause
behind each loss (no driver, a bus that was not ready, traffic), and many
depots in many cities on one screen (choose the city, then the depot). The full
list, with clause numbers, is in [What comes next](docs/next-rules.md).

## For the jury: the pipeline on Condense

- The screen of the running pipeline is public and needs no sign-in:
  <https://app.condense.io/80096560-283e-4ff4-b270-d96c867025a6>
- The pipeline is in our team workspace on Condense, on the page
  "Pipelines". The team name and the team ID are in the submission form.
- It has six running blocks: `cp-bus-simulator`, `cp-gate`,
  `cp-trip-matcher`, `cp-contract-engine`, `cp-dashboard`, and
  `cp-other-device` (the Data Simulator of the Condense Library).
- Our three applications are on the page "Applications", tab "Published":
  `cp-simulator`, `cp-stage` and `cp-dashboard`.
- Pictures of the canvas and of the applications, and the steps to build it
  again, are in [Run it on Condense](docs/run-on-condense.md).
- No password is needed to see the screen. To try the fault control of the
  demo a token is needed; ask the team for it.

## Read more

1. [How it works, block by block](docs/architecture.md): the design, the
   rules, the checks and the limits.
2. [A real depot](docs/real-depot.md): what it needs to run this on real buses.
3. [Run it on Condense](docs/run-on-condense.md): the running pipeline, the
   steps and the variables.
4. [What comes next](docs/next-rules.md): more rules of the contract that the
   same pipeline can track.

## Limits

All data is synthetic. Four rules are priced and a fifth, trip frequency, is
measured and not charged; the other rules of the contract are not built. The packet layout is this project's own, in the style of
AIS 140 devices. The full list is in the
[architecture page](docs/architecture.md), section 10.

## Licence

MIT. See [`LICENSE`](LICENSE).
