# Registry tools

The race engineer continues to coordinate the damage, tyres, and power unit agents.
The agents can use recent telemetry to check their reports.
The race engineer can check race status, deployment, and current flags.

The tools use F1 25 Keyboard Preset 1 by default. The preset includes F for DRS or Straight Mode and M for Overtake.
See the [keyboard bindings](../registries/keyboard_bindings.md).
Set `F1_WHEEL_BINDINGS_FILE` to a UTF-8 Markdown table to use a wheel profile.
The table must have columns for input, position, and bindings.
`registries/wheel_bindings.example.md` shows an example table.
Replace the example values with your own wheel configuration.

The saved event leaderboard from the local simulator is not part of this repository.
The live leaderboard uses the current game telemetry.

## Agent network selection

The 2026 UDP format reports the player's car regulations in packet 16.
The server selects the F1 25 network for a legacy car and the F1 26 network for a 2026 car.
The F1 26 network adds a Strategy Engineer and uses shared telemetry tools with a reader for each specialist.
The Strategy Engineer handles Overtake and lap strategy. Telemetry triggers Straight Mode cues before each zone.
The server waits for a session packet that matches the current car before it starts an agent network.
With 2026 telemetry, it also waits for a valid regulation flag. Each packet can arrive first.
Alerts for the current car wait in the dispatch queues until the network starts.
If a received flag is invalid, the agents are suspended again.

The 2025 UDP format does not provide that regulation flag.
The server keeps the F1 25 network for compatibility with existing F1 25 sessions.
For automatic selection with a 2026 car, set the game's UDP format to 2026.
