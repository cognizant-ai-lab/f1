# Registry tools

The race engineer can consult the damage, tyres, power unit, and strategy agents.
These agents use recent telemetry to check their reports.
The strategy agent can check deployment status and current flags.

Wheel button mappings vary by simulator.
The tools report that a mapping is unavailable when no profile is configured.
Set `F1_WHEEL_BINDINGS_FILE` to a UTF-8 Markdown table to use a wheel profile.
The table must have columns for input, position, and bindings.
`registries/wheel_bindings.example.md` shows an example table.
Replace the example values with your own wheel configuration.

The saved event leaderboard from the local simulator is not part of this repository.
The live leaderboard uses the current game telemetry.
F1 26 packet decoding comes from the separate telemetry change in PR #88.
