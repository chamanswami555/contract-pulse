# What comes next

Four rules of the contract are priced, and trip frequency is measured and
shown. This page lists what the same pipeline can track next. **Nothing on
this page is built**, with one exception that the table names. Every clause
number and
amount is from the public tender (the Gross Cost Contract for electric buses
of the PM E-DRIVE scheme, Article 20 and Schedule S).

## 1. More rules from the same stream

These need no new data. The positions and the timetable are enough.

| Rule | Tender | What the tender charges | How the stream would show it |
|---|---|---|---|
| Trip frequency | clause 20.5 | 94% of the scheduled trips must be completed. Every 1% below costs 1% of the Monthly Fees. | **Measured today:** the trip matcher says when a bus is seen at the last stop of its trip, and the screen shows the share. Not built: its money, inside the one cap of all indicators. |
| Bus kilometres frequency | clause 20.5 | 94% of the scheduled kilometres must be run. Every 1% below costs 1% of the Monthly Fees. | The distance of each bus, from its positions, against the plan. |
| Operational availability | clause 20.3 | 95% of the buses must be available at the start of a shift. Below that: 50 to 70 bus kilometres for each bus that is not available, for each shift. | The bus is at its turn-out place at the scheduled time, or it is not. |
| Late out of a bus | Schedule S, Table A, item 16 | Rs 100 when a bus is more than 15 minutes late at turn out. | The same check as availability, with a time limit. |
| A trip that is not in the schedule | Schedule S, Table C, item 8 | Rs 1,000 | A bus runs a route at a time for which the plan has no trip. |
| Loss of kilometres | Schedule S, Table C, item 12 | Rs 1,000 when a breakdown or an accident costs more than 5% of the scheduled kilometres of a bus on a day. | Kilometres run against kilometres planned, for each bus and day. |

Each one is a new rule in the contract file and a new kind of fact from the
trip matcher. The gate, the topics and the screen stay as they are.

## 2. Rules that need more signals from the bus

The telematics unit of a bus can send more than its position. With these
signals in the packet, the same pipeline could track:

| Rule | Tender | What the tender charges | Signal that is needed |
|---|---|---|---|
| Reliability | clause 20.2 | Breakdowns for each 10,000 km must be 0.5 or less. Every 0.1 above costs 0.1% of the Monthly Fees. | A breakdown event: a fault signal of the vehicle, or a report from the depot. |
| Not stopping at a bus stop | Schedule S, Table A, item 11 | Rs 100 | The door signal, or a packet more often than every 10 seconds. A short stop can fall between two packets. |
| Air conditioning defective on the route | Schedule S, Table C, item 13 | Rs 1,000 | The state of the air conditioning. |
| Tampering with on-board equipment | Schedule S, Table C, item 9 | Rs 1,000 | The tamper alarm of the device. |

## 3. What a data stream cannot see

Many items of the infraction tables are found by an inspector: a damaged
seat, a missing fire extinguisher, a dent, a light that does not work, the
conduct of a driver, a red signal. A vehicle stream does not show them. A
depot learns of them from the notices of the Authority. They are outside
this project.

## 4. The warning on a phone

Today the warning is on the screen. The contract engine already writes each
warning to the `alerts` topic, with the bus, the deadline, the price and the
action. One more block, an Output Connector, could read that topic and send
each warning to the phone of the depot manager. The five blocks that run
today would not change.

With the cause of section 6 the warning can go to the people who can end
it: a bus with a defect to the mechanic or electrician group that looks
after that bus, a missing driver to the duty officer. The depot gives the
list of buses and their groups, as it gives the timetable.

## 5. Many depots, many cities

Today the pipeline serves one depot. An operator has many depots in many
cities, and each city has its own contract. The screen would then begin with
a choice: the city, then the depot, and above them one figure for the whole
company.

![A tree: the bus operator at the top, three cities below it, three depots below the chosen city; depot 1 runs today in the demo and leads to the screen of today; the other cities and depots are the next step](depots.png)

The contract of a city is a file, and the files differ in their values. An
example from public tender documents of CESL (compared by text search on 25
November 2026): the PM E-DRIVE tender asks for 95% of the buses at the start
of a shift, and the three tenders of PM e-Bus Sewa ask for 100. The start
relaxation (5 minutes), the arrival relaxation (10% of the trip time, 15
minutes at most), the cap of 10% on the damages and the data availability of
98% are the same in all four.

What is there already: every trip fact, money message, ledger entry and
alert carries the id of its depot, and the contract and the deployment plan
are files. What is missing: the trip matcher and the contract engine hold
the plan and the counts of one depot only. They would keep them for each
depot id, with the contract file of its city, and the screen would get the
chooser.

## 6. The cause behind each loss

Today the screen says which bus, which route, which minute, which clause and
how much money. It does not say why the bus was late. The positions cannot
show that.

The tender sorts the causes itself (Schedule S, "Lost kilometerage
classification and causes"):

| Class in the tender | Examples in the tender | Charged? |
|---|---|---|
| Staff | not enough staff, sickness, a driver suspended with no replacement | yes |
| Mechanical | not enough buses, a bus that is not serviceable, a breakdown on the route | yes |
| Other | a bus blocked in the garage, a bus discharged on the route, a defective GPS, **a reason that is unknown or in doubt** | yes |
| Traffic | congestion, an accident with no fault of the driver | no |

So a loss with no recorded reason is charged. In a depot the reasons have
owners: the duty officer for a driver who did not come, the mechanic and the
electrician for a repair that was not finished, the tyre fitter, the cleaning
crew for a bus that was not ready. The next step: when a warning comes up, the
depot chooses the cause from this list. The screen then adds up
the money for each cause, each route and each shift: how much the month lost
to missing drivers, how much to buses that were not ready, and where the depot
manager must act first. For a traffic cause the positions of the bus are the
proof that it is not to be charged.
