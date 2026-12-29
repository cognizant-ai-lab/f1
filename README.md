# Formula 1 racing team

<!-- TOC -->
* [Formula 1 racing team](#formula-1-racing-team)
  * [Setup](#setup)
  * [Telemetry](#telemetry)
  * [F1 Race Engineer Hub](#f1-race-engineer-hub)
    * [Race Engineer Hub UI](#race-engineer-hub-ui)
    * [Live telemetry](#live-telemetry)
    * [Capturing telemetry](#capturing-telemetry)
    * [Test data](#test-data)
    * [Replaying telemetry](#replaying-telemetry)
    * [Telemetry-only mode](#telemetry-only-mode)
  * [Reinforcement Learning](#reinforcement-learning)
  * [Agent network](#agent-network)
  * [LLM Configuration](#llm-configuration)
  * [Observability](#observability)
<!-- TOC -->

## Setup

Create a dedicated Python virtual environment:

```bash
python -m venv venv
```

Source it:

* For Windows:

  ```cmd
  .\venv\Scripts\activate.bat && set PYTHONPATH=%CD%
  ```

* For Mac:

  ```bash
  source venv/bin/activate && export PYTHONPATH=`pwd`
  ```

Install the requirements:

```bash
pip install -r requirements.txt
```

## Telemetry

See the EA UDP specifications for [F1 25][ea-f1-25-udp] and the [2026 Season Pack][ea-f1-26-udp].

[ea-f1-25-udp]: https://forums.ea.com/blog/f1-games-game-info-hub-en/ea-sports%E2%84%A2-f1%C2%AE25-udp-specification/12187347
[ea-f1-26-udp]: https://forums.ea.com/blog/f1-games-game-info-hub-en/ea-sports%E2%84%A2-f1%C2%AE25-2026-season-pack-udp-specification/12187347

[F1 25 Telemetry Application (w/ PySide6)](https://github.com/Fredrik2002/f1-25-telemetry-application#)

Test listening to UDP packets:
```shell
python -m test_udp
```

The script listens on `127.0.0.1` by default. If the game runs on another machine (console or PC), listen on all
interfaces:
```shell
python -m test_udp --host 0.0.0.0
```

Run a sample script to capture telemetry:
```shell
python -m telemetry_server --capture
```

## F1 Race Engineer Hub

<img src="race_engineer_hub.png" alt="Race Engineer Hub dashboard" width="800">

1. The top panels report telemetry straight from the game
2. Under each telemetry panel, the 'alerts' are produced by Neuro SAN
  agents constantly monitoring their telemetry data.
3. The bottom Race Engineer Agent is produced by another agent that summarizes the
  specialized agents' findings into what should be communicated to the driver.
4. Contextual information like Lap Timing, Standings and live Track is also updated in real-time.


### Race Engineer Hub UI

In a terminal , start the web app:
```shell
cd race_engineer_hub
npm install
npm run dev
```

Open [http://localhost:8081](http://localhost:8081) in a browser to see the Race Engineer Hub UI. The panels will show "Waiting for telemetry…" until the F1 game starts sending UDP data on port 20777.

### Live telemetry

In another terminal, start the telemetry WebSocket bridge to stream F1 25 or F1 26 UDP data to the web app:

```shell
python -m telemetry_server
```

> ⚠️ **Warning:** The F1 game must be configured to send telemetry to this server's IP address on UDP port 20777. In the game, go to **Settings → Telemetry Settings** and set the **IP Address** and **Port** to match the machine running the telemetry server.
> The assistant detects the game's current UDP format automatically. It supports both **2025** and **2026**.

### Capturing telemetry

Add `--capture` to save all telemetry to `.f1bin` binary files in `data/`. One file is created per session, rotating automatically on session change:
```shell
python -m telemetry_server --capture
```

### Test data

Optional test `.f1bin` telemetry files are stored as GitHub release assets (too large for git). Download them with:
```shell
./scripts/download_test_data.sh
```

You can also download them manually from the GitHub releases page and place them in `data/`.

### Replaying telemetry

Replace the example path with your capture file.

Use `--replay` to play back a captured `.f1bin` file. The web app receives the data as if it were live:
```shell
python -m telemetry_server --replay data/f1_26_capture.f1bin
```

Add `--speed` to fast-forward the replay:
```shell
python -m telemetry_server --replay data/f1_26_capture.f1bin --speed 10x
```

### Telemetry-only mode

Use `--no-agents` to run the telemetry server without initializing AI agents. This is useful for testing the UI and telemetry pipeline without needing LLM API keys:
```shell
python -m telemetry_server --no-agents
```

It can be combined with `--replay`:
```shell
python -m telemetry_server --no-agents --replay data/f1_26_capture.f1bin --speed 10x
```

## Reinforcement Learning

[Explainable Reinforcement Learning for Formula One Race Strategy](https://arxiv.org/abs/2501.04068)

## Agent network

See [Registry tools](docs/registry_tools.md) for live lookups and the optional `F1_WHEEL_BINDINGS_FILE` profile.
The server selects the F1 25 or F1 26 network from the player's car regulations in 2026 UDP telemetry.
The F1 26 network includes a Strategy Engineer for Straight Mode, Overtake, and lap strategy.
The 2025 UDP format selects the F1 25 network.

To test each agent independently, start Neuro SAN Studio:
```shell
python -m run
```
And navigate to [http://localhost:4173](http://localhost:4173) in a browser.
Then choose the agent you want to test and send it a message.

## LLM Configuration

The agent networks use OpenAI GPT-6.1 Terra through the Responses API.
Set `OPENAI_API_KEY` in `.env`.

To switch providers, replace the `llm_config` block in `registries/llm_config.hocon` with the new provider's settings.
Set the corresponding API key in `.env`.

| LLM Provider   | `class` Value  | Links for model names |
|----------------|----------------|-----------------------|
| Amazon Bedrock | `bedrock`      | [Bedrock model IDs](https://docs.aws.amazon.com/bedrock/latest/userguide/model-ids.html) |
| Anthropic      | `anthropic`    | [Claude models](https://platform.claude.com/docs/en/about-claude/models/overview) |
| Azure OpenAI   | `azure-openai` | [Azure OpenAI models](https://learn.microsoft.com/azure/ai-services/openai/concepts/models) |
| Google Gemini  | `gemini`       | [Gemini models](https://ai.google.dev/gemini-api/docs/models) |
| NVIDIA         | `nvidia`       | [NVIDIA models](https://build.nvidia.com/explore/discover) |
| Ollama         | `ollama`       | [Ollama library](https://ollama.com/library) |
| OpenAI         | `openai`       | [OpenAI models](https://platform.openai.com/docs/models) |

For full details on LLM configuration options (temperature, max_tokens, per-agent overrides, etc.), see the [Neuro SAN Studio User Guide](https://github.com/cognizant-ai-lab/neuro-san-studio/blob/main/docs/user_guide.md).

## Observability

The agent network supports observability via [Neuro SAN Studio](https://github.com/cognizant-ai-lab/neuro-san-studio) plugins. Available providers:

- **LangSmith** — add to `.env` (no plugin required):
  ```
  LANGSMITH_TRACING=true
  LANGSMITH_API_KEY=lsv2_...
  ```
- **Langfuse** — trace collection, cost tracking, and performance metrics (supports cloud and self-hosted)
- **Arize Phoenix** — AI observability and tracing

For setup instructions, see the [Neuro SAN Studio Observability docs](https://github.com/cognizant-ai-lab/neuro-san-studio/blob/main/docs/plugins.md#observability).

## Push-to-talk

Install the optional dependencies with `python -m pip install -r requirements-voice.txt`.
Set `RACE_VOICE_ENABLED=true` and `OPENAI_API_KEY` in `.env` to enable push-to-talk.
Hold T to talk when you use a keyboard or game controller.
When the server detects a wheel on Windows, hold wheel button 3 instead.
Release the control to send your message.
Each hold captures up to 15 seconds and sends the audio to GPT-Live-1.2.
The race engineer replies through GPT-Live-1.2 with Marin as the default voice.

The server detects common wheel names.
If it does not detect your wheel, set `RACE_WHEEL_DEVICE_ID` to its zero-based Windows joystick ID.
If the default microphone is unavailable, set `RACE_MIC_DEVICE` to an input device index or name.
The microphone records only while you hold push-to-talk.

### macOS permissions

The telemetry server uses Core Graphics to read the physical T key.
You do not need `sudo`.

1. Open **System Settings → Privacy & Security → Input Monitoring**.
2. Enable the app that runs the telemetry server, such as Terminal, iTerm, or Visual Studio Code.
3. Under **Privacy & Security → Microphone**, enable the same app.
   If the app does not appear, allow microphone access when macOS asks.
4. Quit and reopen the app.
5. Activate the virtual environment and run your telemetry replay again.
6. When Driver Radio shows **Hold T**, hold T to speak. Release T to send your message.
