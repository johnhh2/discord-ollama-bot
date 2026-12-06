# discord-ollama-bot

[![CI](https://github.com/johnhh2/discord-ollama-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/johnhh2/discord-ollama-bot/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A self-hosted Discord bot for a group of friends: chat with a local LLM through [Ollama](https://ollama.com), a coin economy with casino games, chess against a bot that plays like a human, an idle RPG, and notices from your game servers.

<!-- TODO: screenshot in docs/images/ (e.g. !ask streaming, the scratchoff message, the !shop panel, a chess board) -->

It runs on your own hardware. Chat goes to a model on your LAN, so there are no API keys or per-token costs, and the games and economy keep working when the model is down. It has run on one community's server since April 2026.

## What it does

- **AI chat.** @mention the bot or use `!ask`; each conversation gets its own thread, and answers know the server's commands. `/ask` works in DMs.
- **Economy and casino.** Daily rewards and scratch-offs, slots with a progressive jackpot, blackjack, races and a monthly lottery. Savings earn interest, property deeds pay rent, and `!steal`, `!mug` and `!bankheist` take coins from other players (insurance pays some back).
- **Games.** Chess against friends or a bot whose strength you pick by Elo, plus tic-tac-toe, Connect 4 and hangman, each in its own thread. `!idle` is an idle RPG with its own map and gold.
- **Shop.** Coins buy Discord effects: nicknames, roles, channel renames, text effects on another user, or a message read aloud in a voice channel.
- **Game servers.** Up/down, player and update notices for Minecraft Bedrock, V Rising and Vintage Story, and a Minecraft shop that trades in-game items.
- **Server admin.** Four permission tiers, per-server feature switches, and private `/settings`, `/shop` and `/admin` panels, so nothing has to be typed from memory.

[docs/features.md](docs/features.md) covers every feature. In Discord, `!help` lists the commands.

## Run it yourself

You need:

- A [Discord application](https://discord.com/developers/applications) with all three privileged intents switched on (Bot → Presence, Server Members, Message Content). Login fails without them.
- A MariaDB database. Empty is fine.
- [Ollama](https://ollama.com) on the host or your LAN. The default `dolphin3:8b` is about 5 GB, and a GPU with that much VRAM keeps replies quick.
- A Docker host. The bot needs little; production is a low-power NAS.

```bash
git clone https://github.com/johnhh2/discord-ollama-bot.git
cd discord-ollama-bot
cp .env.example .env       # fill in DISCORD_TOKEN and DB_* values
docker compose up -d
docker compose logs -f
```

The schema is created and upgraded by migrations at boot, so there's no setup step for the database.

| Setting | What it's for |
|---|---|
| `DISCORD_TOKEN` | **Required.** The bot's token |
| `DB_HOST` / `DB_PORT` / `DB_USER` / `DB_PASSWORD` / `DB_NAME` | **Required.** MariaDB connection |
| `BOT_ADMIN_IDS` | Discord user IDs that get the bot admin tier |
| `OLLAMA_HOST_IP` | IP of the machine running Ollama; leave it unset if that's the Docker host |
| `OLLAMA_MODEL` | Default model (default `dolphin3:8b`) |

The other settings, including the game servers and voice announcements, are in [docs/self-hosting.md](docs/self-hosting.md). To run the published images or auto-update through Portainer, see [docs/deploying.md](docs/deploying.md).

Without Docker, `pip install -r requirements.txt` and `python main.py`. MariaDB is still required.

## How it's built

Solid lines are required; dotted lines are optional and switch on with their settings.

```mermaid
flowchart LR
    subgraph Discord
        U[Users] <--> G[Discord Gateway]
    end
    subgraph "Your hardware"
        subgraph "Bot container (read-only, all caps dropped)"
            B[discord.py bot]
            SF[Stockfish + Maia/lc0<br/>chess engines]
            H["/healthz · /metrics · /state<br/>(loopback only)"]
        end
        M[Read-only MCP sidecar<br/>shares the bot's network]
        O[Ollama<br/>local LLM]
        DB[(MariaDB<br/>migrated at boot)]
        TTS[Wyoming TTS<br/>e.g. Piper]
        MC[Minecraft Bedrock<br/>status + SSH console]
        GS[V Rising · Vintage Story]
    end
    A[AI agents on your LAN]
    G <--> B
    B -->|streaming completions| O
    B -->|aiomysql pool| DB
    B --> SF
    B --- H
    B -.->|voice announcements| TTS
    B -.->|RakNet ping · block shop| MC
    B -.->|Steam query · TCP| GS
    A -.->|bearer token| M
    M -.->|SELECT-only account| DB
    M -.->|live state| H
```

- Python 3.10 and discord.py 2.x. State is held in memory and written through to MariaDB.
- The schema is 90+ numbered SQL migrations, applied at boot, checksummed and forward-only.
- About 2,900 tests run against an in-memory database and a fake Discord, so `pytest` needs no token, database or Ollama.
- [CI](.github/workflows/ci.yml) runs ruff, gitleaks, bandit, pip-audit, the tests and a Trivy image scan on every pull request and push to `main`, then publishes the image it scanned to GHCR.
- An optional sidecar gives AI agents on the LAN read-only access to the database over MCP ([botmcp/README.md](botmcp/README.md)).

[docs/architecture.md](docs/architecture.md) has a diagram, a map of the code and the design rules it follows.

## Limitations

- One bot process on one host; there's no sharding.
- Pinned to Python 3.10, so a few dependency updates wait on a runtime upgrade.
- Built for one community, so the defaults (a 5am Central daily reset, prices, odds) reflect it.

## Run the tests

```bash
pip install pytest pytest-asyncio
pytest -q
```

The full list of CI checks, and how to run them locally, is in [docs/architecture.md](docs/architecture.md#tests-and-ci).

## License

MIT. See [LICENSE](LICENSE). The idle RPG's mechanics follow the IRC IdleRPG and [sizzlorox/Idle-RPG-Bot](https://github.com/sizzlorox/Idle-RPG-Bot) (MIT); its writing is original.
