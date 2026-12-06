# Architecture

How the bot is put together, for anyone reading or changing the code. [CLAUDE.md](../CLAUDE.md) has the full set of rules each subsystem follows; this page is the overview.

## Overview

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

State is loaded into memory at boot and written through to MariaDB on change. Ollama is a soft dependency: if it's down, `/healthz` reports "degraded" and everything except chat keeps working. Discord and the database are hard dependencies and return 503.

[feature-map.html](feature-map.html) is an interactive map of how the features depend on each other, built from the import graph. Open it in a browser and hover a node to see what it uses and what uses it.

## Code map

| Path | What's there |
|---|---|
| `main.py`, `src/core.py` | Entry point, bot factory, extension loading, and the global permission and feature gates every command passes |
| `src/cogs/` | The command groups (admin, ai, economy, shop, idle, minecraft, …) |
| `src/config.py` | Every environment variable and tuned constant (prices, odds, caps) |
| `src/state.py` | The in-memory state loaded at boot |
| `src/persistence/` | Save and load functions, one module per domain |
| `src/migrations.py`, `migrations/` | The migration runner and the numbered SQL files that define the schema |
| `src/economy.py` | Balances, the daily reset, savings, jail |
| `src/permissions.py`, `src/command_perms.json` | Permission tiers and each command's tier |
| `src/ai.py`, `src/command_reference.py` | Ollama streaming and rate limits; the command reference the model receives |
| `src/games/`, `src/gambling/` | Chess and its engines, blackjack, hangman, tic-tac-toe, Connect 4, races; slots, flip, scratchoffs |
| `src/idlerpg.py`, `src/cogs/idle_cog.py` | The idle RPG's rules as pure functions (every roll takes an `rng`), and its Discord side |
| `src/panel.py`, `src/forwarding.py`, `src/*_hub.py` | Button panels and the helpers that turn a click into the typed command |
| `src/connection.py`, `src/server_notices.py` | The connection watchdog and game-server notices |
| `src/health.py` | `/healthz`, `/metrics` (Prometheus) and `/state`, on loopback only |
| `botmcp/` | The read-only MCP sidecar: its own image, lockfile and tests |
| `tests/`, `tests/fakes/` | The test suite, the in-memory database and the fake `discord` module |
| `scripts/` | Schema regeneration, MCP grants, the idle RPG balance simulation |

## Design rules

These hold across the codebase. Each one exists because breaking it caused a bug or would.

- **Claim before awaiting.** asyncio only yields at `await`, so a check followed by an await and then a write lets two invocations of the same command both pass. Gated commands claim their slot synchronously and roll back on failure. Race tests patch the first await in the window to yield, since the fake database never does.
- **One gate for permissions and features.** Every command's tier and feature switch are checked in one place in `src/core.py`, never in per-command decorators. Subcommands resolve to their parent's entry, so nothing slips through a group.
- **Buttons forward to commands.** Every button, dropdown and form ends by calling the typed command's callback, so the checks, confirmations and side effects can't drift apart.
- **Every entry point checks the blocklist.** Reactions, buttons and slash commands bypass `on_message`, so each handler that acts for a user checks `is_silenced` itself.
- **Forward-only migrations.** A migration is never edited after it runs; checksums stop boot if one is. A fix is the next migration.
- **Global state stays global.** Balances, artifacts and property deeds belong to a user, not a server. Commands that change them are restricted to the bot's owners, and per-server overrides can't reach them.
- **No exchange between currencies.** The idle RPG's gold and the Minecraft shop's blocks never convert to or from coins, so neither can be used to farm the main economy.

## Trade-offs

- **In-memory state with write-through.** Reads are instant and the code stays simple, but there's exactly one bot process and no sharding.
- **Prefix commands first.** Most commands are `!` commands; only a few are slash commands. Discord caps an app at 100 slash commands, `*args` can't be a slash option, and hidden commands need silent denials. Discoverability comes from panels and `!help` instead.
- **Tests on SQLite, production on MariaDB.** The fake database translates MariaDB SQL to SQLite and builds its schema from the real migrations, so the suite runs anywhere in seconds. The cost is a translation layer to maintain, and a dialect gap it can miss.
- **Reactions only where they must survive a restart.** Discord throttles adding reactions, so most interactions are buttons. Reactions remain on the dailies message, coin drops, bounties and polls, which anyone can press and which outlive a restart.
- **A pre-shared token for the MCP sidecar.** It's LAN-only and read-only, so a bearer token compared in constant time was chosen over OAuth. The sidecar holds no secret besides that token and a SELECT-only database account.

## Runtime

- The container runs with a read-only filesystem, every capability dropped, `no-new-privileges` and a 512 MB memory limit.
- Production is a low-power NAS CPU without AVX, so lc0 (the engine behind Maia) is built from source for `x86-64-v2`, and the build fails if `-march=native` comes back.
- Discord's edge sometimes returns 503. Replies and DMs retry it on a short schedule; one that survives the retries asks the user to try again instead of filing a bug report.
- When the bot loses its own connection, failed game-server checks are set aside and one summary is posted afterwards, instead of a burst of false offline alerts ([self-hosting](self-hosting.md#when-the-bots-connection-drops)).

## Tests and CI

`pytest -q` runs the whole suite (about 2,900 tests) with no token, database server or Ollama. Every push to `main` and every pull request runs these gates in [ci.yml](../.github/workflows/ci.yml):

- `ruff check src/ tests/`
- `gitleaks detect` over the full history
- `bandit -r src/ --severity-level medium`
- `pip-audit --strict` against the hash-pinned `requirements.lock`
- `pytest`
- a container build and a Trivy scan of it

CI then publishes the image Trivy scanned, not a rebuild, to GHCR. A `v*` tag moves the branch Portainer polls, so the server needs no inbound ports ([deploying](deploying.md)).

To run the Python gates locally (gitleaks and Trivy are separate binaries):

```bash
pip install ruff bandit pip-audit
ruff check src/ tests/
bandit -r src/ --severity-level medium
pip-audit -r requirements.lock --strict $(grep -v '^#' .pip-audit-ignore | sed 's/^/--ignore-vuln /')
gitleaks detect --source . --redact --exit-code 1
```

Suites worth reading:

- Concurrency races: [test_economy_flows.py](../tests/test_economy_flows.py), [test_shop.py](../tests/test_shop.py)
- Migration ordering and checksums: [test_migrations.py](../tests/test_migrations.py)
- Recovery of scheduled events missed during downtime: [test_downtime.py](../tests/test_downtime.py)
- Chess engine integration: [test_chess_bot.py](../tests/test_chess_bot.py)
- Minecraft monitor flap suppression: [test_minecraft.py](../tests/test_minecraft.py)
