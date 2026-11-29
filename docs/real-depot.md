# A real depot

The demo runs on simulated buses. This page says what a real depot needs to
run Contract Pulse on its own buses.

The public tender asks for a tracking unit on every bus (AIS 140) and for its
live data. So a real depot has the stream already.

![The real-life flow: the tracking unit on each bus sends packets to the operator's telematics server; an input connector on Condense reads that stream; the gate, the trip matcher, the contract engine and the dashboard are the same as in the demo; the depot adds its deployment plan and its contract; the control room and the contract team use the screen](flow-real.png)

The depot brings three things:

1. **An input connector** that reads the packets of its own devices into a
   Kafka topic. It takes the place of the simulator.
2. **Its deployment plan**: buses, routes, stops and start times. The trip
   matcher compares the stream with it.
3. **The values of its contract** in the contract file. No code changes.

What is ready and what is not:

- Ready: the gate, the trip matcher, the contract engine and the dashboard,
  with four rules priced and a fifth measured, running on Condense.
- Not ready: the connector for a real device format (the demo uses its own
  packet layout in the style of AIS 140), the other rules of the contract,
  and tests on real data.
