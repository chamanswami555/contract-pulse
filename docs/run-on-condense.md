# Run Contract Pulse on Condense

The whole project is one container image. A variable, `CP_ROLE`, chooses
which of the five blocks a container is.

## The running pipeline

The six blocks on the pipeline canvas of Condense, all running (screenshot
of 29 November 2026): the five blocks of our own, and `cp-other-device`, the
Data Simulator of the Condense Library. The blocks have no lines between
them on the canvas: they are joined by their Kafka topics.

<img src="pipeline.png" alt="The Condense pipeline canvas with six running blocks: cp-gate, cp-trip-matcher and cp-contract-engine (Transform, from the application cp-stage), cp-dashboard (Output), cp-bus-simulator (Input) and cp-other-device (Input, Data Simulator)" width="260">

The three published applications of our own behind them (screenshot of 28
November 2026, version 0.4.0; the dashboard and the stage application are on
0.4.3 since):

![The three published applications on Condense: cp-simulator as Input Connector, cp-stage as Transform and cp-dashboard as Output Connector, each on version 0.4.0](applications.png)

Vapr, the assistant of the platform, was asked for the details of the current
pipeline (29 November 2026, before the sixth block was added). It reads the
five nodes, and what each one uses:

<img src="vapr-overview.png" alt="The answer of Vapr: pipeline overview Contract Pulse, 5 nodes (1 Input, 3 Transforms, 1 Output), no edges defined" width="520">

<img src="vapr-pods.png" alt="The answer of Vapr: the pod of each of the five nodes with its CPU and memory; together 35 millicores and about 1 GB" width="620">

At that moment the whole pipeline used 35 millicores of CPU and about 1 GB
of memory.

## Steps

1. Create the eight topics of a run in the Kafka dashboard. With the prefix
   `team` and the run `r1` they are `team_cp_r1_telemetry_raw`,
   `team_cp_r1_telemetry_clean`, `team_cp_r1_telemetry_rejected`,
   `team_cp_r1_trip_events`, `team_cp_r1_money_state`,
   `team_cp_r1_money_ledger`, `team_cp_r1_alerts` and `team_cp_r1_control`.
2. Create an application, open its editor, and bring this repository into the
   workspace.
3. Add the variables from [`condense/variables.json`](../condense/variables.json)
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

7. Optional, a device of another make: in the Library, deploy the Data
   Simulator (type Telematics, interval 5000 ms) with the raw topic as its
   Output Topic and the same broker sign-in. Its messages are not in the
   packet format of the fleet. The gate refuses each one with the reason
   `bad_frame` and writes it to the rejected topic; the screen counts them.
   On the running pipeline this block is named `cp-other-device`.

To update a running pipeline, start the engine again before the trip matcher.

## Variables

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
[`.env.example`](../.env.example).
