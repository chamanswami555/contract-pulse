# Run Contract Pulse on Condense

The whole project is one container image. A variable, `CP_ROLE`, chooses
which of the five blocks a container is.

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
