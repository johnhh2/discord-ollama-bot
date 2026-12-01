# discord-ollama-bot — a self-hosted AI Discord bot

[![CI](https://github.com/johnhh2/discord-ollama-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/johnhh2/discord-ollama-bot/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![discord.py](https://img.shields.io/badge/discord.py-2.x-5865F2.svg)](https://github.com/Rapptz/discord.py)
[![Docker](https://img.shields.io/badge/docker-compose-2496ED.svg)](docker-compose.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A Discord bot that runs entirely on your own hardware: chat with a local [Ollama](https://ollama.com) LLM — no API keys, no per-token costs, no data leaving your network — plus a full virtual economy, casino games, a chess engine that plays like a human, a shop that spends coins on real Discord effects, and a tiered permission system. Backed by MariaDB, deployed with Docker.

**110+ commands · 2,500+ tests · more test code than source code · zero external AI services**

<!-- TODO: demo GIF or screenshot here — a short clip of !ask streaming + a !slots spin sells this better than any text. -->

## Why this exists

Most AI Discord bots are thin wrappers around a paid API. This one talks to an Ollama instance on your LAN, streams responses as they generate, and throttles concurrent generations with a global semaphore so one GPU can serve a whole server. Everything else — the economy, games, and moderation — works even when the LLM is down (the health endpoint reports "degraded", not dead).

## How it runs

```mermaid
flowchart LR
    subgraph Discord
        U[Users] <--> G[Discord Gateway]
    end
    subgraph "Your hardware"
        subgraph "Bot container (read-only, all caps dropped)"
            B[discord.py bot<br/>110+ commands]
            H["/healthz + /metrics<br/>(loopback only)"]
        end
        O[Ollama<br/>local LLM on GPU]
        DB[(MariaDB<br/>schema-migrated at boot)]
        SF[Stockfish + Maia/lc0<br/>chess engines]
        MC[Minecraft Bedrock server<br/>optional]
    end
    G <--> B
    B -->|streaming completions| O
    B -->|aiomysql pool| DB
    B --> SF
    B -.->|RakNet UDP ping| MC
    B -.-> H
```

## Features

Every command is a `!` command. A few are also slash commands, same behaviour either way: `/ask`, `/help`, `/balance`, `/savings`, `/profile`, `/streak`, `/bugreport`, `/featurerequest`, `/subscribe`, `/unsubscribe`, plus the private panels `/settings`, `/shop` and `/admin`.

### 🤖 LLM chat, locally hosted
- `!ask` — conversational Q&A; each conversation gets its own thread with isolated context
- `!continue`, `!tldr`, `!story`, `!roleplay` — follow-ups, summarization, and persona modes
- Per-guild model selection, with separate models per mode (`!model`, `!codingmodel`, `!roleplaymodel` — run bare, each offers a dropdown of the models Ollama has installed; the AI page of `!settings` has the same)
- Custom system prompts per channel (`!setprompt`, or the AI page of `!settings`), channel-scoped passive replies to an @mention, per-user rate limiting via a token bucket. DMs answer commands only — `/ask` is the way to chat there
- Every `!ask` and @mention answer carries a reference of the bot's commands, generated from the command tree on each request, so the model can explain any command and is told never to invent one
- Streaming output with a global semaphore so a single GPU is never oversubscribed

### ♟️ A chess bot that plays like a human
`!chess @TheBot 1400` (or `!chessbot 1400`) gives you an opponent that actually plays like a 1400 — not a crippled engine that alternates brilliancies and free queens.
A bare `!chessbot` shows your ladder instead: this lottery's free tickets, your best defeat, first-win bonus progress, and a Play button for the suggested next Elo.

| Requested Elo | Engine behind the board |
|---|---|
| 100–1000 | Maia 1100 blended with calibrated random-move noise |
| 1100–1900 | [Maia](https://maiachess.com) human-trained neural networks (one per 100-Elo bin) via lc0 |
| 2000–3190 | Stockfish at native strength |

Ratings are **Lichess-scale** (Maia is trained on Lichess games at each rating). If you think in chess.com terms, pick ~200–400 higher than your chess.com rating below 2000; the two scales converge above that. The 2000+ tier is approximate — Stockfish's built-in limiter is engine-pool-calibrated — so read those labels as "roughly this strong". Post-game analysis estimates use the same scale.

PvP works too, with SAN/UCI move input, board rendering, threat analysis (`!chessthreats`), and archived games (`!chess view <id>`). `!chess shop` sells piece sets and board themes for the Elo you've beaten rather than coins (the priciest need a win over an 1100+ bot); `!chess <name>` equips one.

### 🎰 Economy & casino
- `!daily` rewards with streaks (5am CT reset, DST-aware), `!savings` with compounding interest, `!pay`, `!graph` for balance history
- `!assets` real estate — unique bot-wide properties (10k–3m 🪙): 36 on the market from the start and 42 more released one at a time at the daily reset as the economy grows, paying 1.1% of their price per day, banked automatically with your daily claim, with a cross-server player marketplace (`!assets sell <name> <price>`; lowball listings get an instant 75%-of-value bank buyback offer), one named upgrade per property (+35–75% revenue), and renameable businesses (`!assets rename`)
- `!slots` with a progressive jackpot, `!blackjack`, `!flip`, `!scratches`, and a monthly `!lottery` drawn on the 1st of each month at 6pm CT (one 1,000-coin ticket per user per server per day — bought from the 🎟️ button under your finished scratchoffs or a `!lottery` confirm prompt; sales close from 5pm CT on draw day until the next 5am reset, so a fresh lottery's first tickets sell the following morning — plus up to 2 free tickets per lottery for beating a 600+ Elo chess bot — a global monthly cap shared across servers that resets with each draw)
- `!session` opens a gambling thread off the game channel — anyone can play, only `!slots`, `!flip`, `!scratches`, `!blackjack` and `!race` work inside (listed at the top of the thread), and the thread renames itself after the biggest winner ("Alice gained 1,200 coins") or, if nobody is up, the biggest loser (updated at most once every 5 minutes — Discord rate-limits thread renames); the owner or an admin closes it with `!stop`
- Crime layer: `!steal` (a panel that previews the odds, payout and jail time before you submit: a pocket, or a property for two days of its rent, which cuts its income until the owner runs `!assets repair` or switches on `!assets autorepair`), `!mug`, `!bankheist` co-op heists, `!jail` / `!bail` / `!jailbreak`, and three-tier personal insurance (`!shop insurance`) that refunds 50/75/100% of what crime takes from you (up to 100k/200k/400k per robbery, for 1k/3k/6k a day) — the thief still gets paid; the insurer covers you. Bare `!shop insurance` is a menu whose pick subscribes, renewing daily at the 5am reset. Property insurance pays repair bills, and with a deed's security upgrade calls investigators who raise the thief's arrest odds
- `!bounty <coins> [duration] <condition>` — escrowed rewards anyone can claim, with author accept/reject via DM and a community-vote contest path
- `!leaderboard`, `!records`, `!economy` server overview
- Optional dailies channel (`!settings channel dailies`) — a self-cleaning channel with a single "Claim your dailies" embed; reacting 🗓️ claims the daily reward and plays all scratchoffs. Once they're revealed, buttons under them bet the daily reward + scratchoff winnings on a coin flip, slots or a race against the bot, or buy the day's lottery ticket. ⚙️ opens your own settings: reveal scratchoffs one at a time with a Scratch button (`!daily instant off`), or add property revenue to the bet (`!daily property on`). Results auto-delete after 5 minutes (unfinished scratchoffs, and results with 10k+ won or lost, stay longer), and the claim reactions reset at 5am CT

### 🛒 Shop with real consequences
Coins buy actual Discord effects: nicknames, role creation/colors, channel renames and locks, mock/curse/ragebait text effects, taxing another user, UNO-reverse cards, a message read aloud in a voice channel (`!shop announce`, 100 coins a character), and social insurance (1k a day) that blocks all of the above. Crime is covered by personal insurance, which refunds rather than blocks. Prices are centrally tuned in [src/config.py](src/config.py).

`!artifacts` sells nine permanent upgrades unlocked by level (5 through 45) and owned across every server: a bail discount, a steal boost, an extra daily scratchoff, an NPC heist partner, a property upgrade discount, and more.

### 🎮 Games & progression
- `!hangman` (~7.5k-word list, rarity-weighted payouts), `!ttt`, `!c4`, `!race` (multiplayer with a shared pot, or `!race @Bot [amount]` — a coin flip with a track, playable with no coins at all), `!puzzle`
- Chess, hangman, tic-tac-toe and Connect 4 each play out in their own thread under the channel they were started from; the thread is renamed with the result (`👑 X won against Y`) and closed when the game ends
- Per-guild XP and levels (`!lvl`, `!levels`, `!profile`) with commands unlocked as you climb: savings at 3, roles at 5, `!steal` at 10, `!mug` at 13, `!bankheist` at 15, channels at 20, the pricier property tiers at 15–25
- An idle RPG (`!idle join <class>`) in the spirit of the IRC classic: characters level up on a timer while their player is online, and there is nothing else to do. Characters wander a shared 500×500 map (`!idle map`) — or walk to a town on purpose with `!idle travel` — fight whoever they bump into and the monsters of whatever region they're crossing (after sizzlorox's Idle-RPG-Bot), and walk it on journey quests. The game has its own gold — earned by playing, spent at town markets (`!idle shop` near a town, health potions included — drunk on their own when a fight goes badly; characters also trade on their own when they walk into one), bet on duels and at the towns' gambling tables (after sizzlorox's bot: characters gamble on their own in town, capped per visit), and never exchangeable with the bot's coins. Items, battles, godsends, quests, nine alignments, a daily duel and prestige all happen on their own; each character's story unfolds in its own thread. Every subcommand also works bare (`!map`, `!travel`, `!status`, `!store` for the market); a bare `!idle` opens one panel — your sheet and the map on top, a page dropdown for the town, the road, your character, the realm and the rules, the page's actions as buttons, and every reply shown in place — the help card carries a topic menu and a Join button, and a character's feed thread accepts only the game's commands. Enabled per server with `!settings channel idle #channel`; `!settings idle-enroll on` quietly gives every member with a bot role a character to claim later, without a single ping. Every few days a world event rolls in — a blood moon, an invasion, a storm over one region, a power hour — and `!idle bless` spends one player's gold on an hour's speed for everyone, the game's one cooperative act. Towns hand out hunts (or you take one off the board with `!idle hunt`), and a traveller keeps to a town a quarter of an hour on arrival; kills fill a loot bag that a market empties and a death loses; titles, once earned, are kept. Sharing a voice channel with someone runs you 10% faster. A pinned standings board and `!lb idle` rank the server, `!settings idle-pace` picks the lively default or the IRC classic's odds, and `!idle rules` / `!idle lore` explain the world

### ⛏️ Minecraft server status
- `!mc` (aliases `!minecraft`, `!mcstatus`) — live Bedrock server status over a RakNet UDP ping: player count, latency, version, server name, gamemode
- Background monitor posts up/down alerts, player-count notices ("a player joined — 3/10 online") and server update alerts ("1.21.51 → 1.21.60"; a downgrade is announced as a rollback) to the channel set with `!settings channel game-servers`, shared with V Rising and Vintage Story. An update is a restart, so the update alert stands in for the back-online notice rather than following it. The last version seen is persisted, so an update that lands while the bot is down is still announced on the first poll after boot
- The bot's presence rotates through active status lines: the Minecraft player count (shown while at least one player is online), today's scratchoff total (shown once more than 3 cards have been scratched since the 5am CT reset), and today's lottery ticket sales (shown once at least one ticket has been bought)
- `!graph minecraft` — server ping over the last 2 weeks as an averaged line with a min/max band: hourly resolution from the ~60s polls of the last 7 days, daily avg/min/max rollups beyond that (kept ~10 years); downtime shows as dips to 0. Daily bars overlay the chart with each day's peak concurrent players, join count, and total player-hours (count-based — the Bedrock pong never carries names; also kept ~10 years)
- Works against any reachable Bedrock endpoint (e.g. an [itzg/minecraft-bedrock-server](https://github.com/itzg/docker-minecraft-bedrock-server) container on the same host) — status needs only the UDP ping, no docker socket; only the block shop below needs the server console
- **Block shop** (`!mc shop`, off by default — `!settings minecraft-shop on` per server, plus `MC_CONSOLE_HOST` / `MC_CONSOLE_PASSWORD` pointing at the itzg image's SSH remote console): sell ores and building blocks straight out of your in-game inventory for 🟫 **blocks**, the shop's own currency, and spend them on decorative blocks delivered into your inventory. Blocks can't be bought with coins, paid or won — selling is the only way in. The sell side takes nothing a farm makes (no iron, gold, wool or generator stone), the buy side sells nothing that turns back into a resource (no wood, ingot blocks or hay), and everything that's both bought and sold pays back half its price, so crafting can't mint blocks. Coal, copper, lapis, quartz, diamond and netherite (and their ores) sell at fixed prices; the rest follows verzion's economy price guide's method. `!mc link <gamertag>` sends a code in-game (you must be online) and `!mc verify <code>` claims it; `!mc blocks` shows the purse
- `!settings minecraft-joins off` keeps the up/down and update alerts but drops the player joined/left notices

### 🧛 V Rising and 🌲 Vintage Story server notices
- Set `VRISING_SERVER_HOST` and/or `VINTAGESTORY_SERVER_HOST`, and they post to the same `!settings channel game-servers` as Minecraft: the same up/down and update alerts
- `!gameservers` (`!servers`, `!server`, `!gameserver`) shows every configured server at once; `!vrising` and `!vintagestory` (also `!servers vrising|vintagestory`) show one, and `!servers minecraft` runs `!mc`
- V Rising is read over the Steam server query (A2S), so it also posts player joined/left notices (`!settings vrising-joins off` turns them off). A2S only answers while the server is listed on Steam; to stay unlisted, enable RCON in `ServerHostSettings.json` and set `VRISING_RCON_PORT` instead, which gives online/offline only (no players, join notices or update alerts)
- Vintage Story has no query protocol: online means the game port accepts a connection, and the version comes from the public master list, so update alerts need the server to be advertised (`AdvertiseServer`). No player count

### 🌐 When the bot loses its internet connection
- Server checks that fail while the bot is offline, or while a server's hostname won't resolve, are ignored. They don't post offline alerts or count against Minecraft's uptime
- After an outage of five minutes or more, servers that share the bot's connection get one "Internet Connection Restored" summary instead of separate alerts. It's posted a couple of minutes after the connection returns, with how long it was down and each server's current status. Servers on other networks only post if something changed
- Shared servers are detected by comparing addresses. If that's wrong (a VPN or CGNAT, for example), set `MC_SERVER_NETWORK`, `VRISING_SERVER_NETWORK` or `VINTAGESTORY_SERVER_NETWORK` to `same` or `remote`
- For 15 minutes after reconnecting, it takes five failed checks in a row to post an offline alert instead of two
- Server notices Discord couldn't accept are retried until delivered, unless the bot restarts first. Out-of-date ones are replaced, and player joined/left notices aren't retried

### 🔌 Read-only MCP server for your agents

An optional sidecar ([botmcp/](botmcp/)) exposes the database and the bot's live state to AI agents (Claude Code, for one) over the Model Context Protocol — nineteen fixed, read-only tools and a schema resource, nothing that can write. It runs as its own container with a SELECT-only database account and a bearer token, binds to one LAN address, and withholds everything users typed, display names and every credential by design; the allowlist is checked against the live schema in CI, so a new table can't leak until someone classifies it.

### 🛡️ Moderation & administration
- Three-tier permission system (`everyone` / `server_admin` / `bot_admin`) declared in one JSON file, with per-guild user overrides via `!setperm`
- A `hidden` flag makes sensitive admin commands invisible to unauthorized users — denied silently, no error message
- Per-server feature switches: the economy (and its extensions — gambling, savings, assets, the shop and artifacts) and the AI can each be turned off with `!settings features`. Off means off — the commands refuse, the menus stop listing them, the passive bits (shop effects, @mention replies, the dailies buttons, the lottery draw) stop too. On joining a server the bot asks these as a short set of button questions any admin can answer; `!settings setup` asks them again
- An optional bot-wide interest curve: a bot admin picks Small (2-9 players), Medium (10-99 players) or Large (100+ players) with `!settings interest`, optionally starting partway along it, and savings interest and property revenue start high and fall over time, in every server.
- `!shop` (or `/shop`, which only you see) is one panel: pick a section — nicknames, roles, channels, fun & social, insurance, leveling, artifacts, assets, bounties — then an item; targets, roles, channels and names come from pickers and forms, and every purchase still asks you to confirm. Every typed `!shop …` form keeps working
- Buttons where typing used to be: game and AI-thread invites are Accept / Decline, the bank-heist lobby is Join / Leave / Start / Cancel, and every AI story, roleplay or RPG post carries Continue / Invite / Stop for the thread's group
- `!admin` (or `/admin`, which only you see): moderation, effects, permission overrides, coin and XP grants and counters as pickers and forms, showing only what your tier allows
- More clicks in place of syntax: `!graph` is a panel of every graph; `!records` and `!leaderboard` switch scope with buttons; your `!wallet` and `!savings` cards carry Deposit / Withdraw (and Pay / Shop); and a bare `!chess view`, `!chess shop`, `!puzzle`, `!issue`, `!featurerequest`, `!ask`, `!story` or `!roleplay` opens a picker or a form instead of printing its usage
- Full audit log of admin actions; Docker-aware `!restart`; `!settings` (or `/settings`, which only the admin sees) for per-guild configuration — one panel with a category dropdown and a setting dropdown: toggles flip on the spot, everything else opens a form (channel pickers, text boxes, a dropdown of installed models), and nothing is typed after the command. Every channel setting also lives under `!settings channel …`, and any settings command run bare (`!settings channel game`, `!settings shop`, `!settings tax-aliases`) opens its own dropdown, toggle buttons, pick-list or Add/Remove editor instead of needing the full syntax
- Built-in issue tracking: users file `!bugreport` / `!featurerequest` from inside Discord
- `!subscribe <voice-channel>` DMs you when that channel goes from empty to active; `!unsubscribe <voice-channel>` (or `!unsubscribe all`) stops it. The name is matched like a username: case-insensitive, part of it is enough, and when it fits several channels (or none) a dropdown asks which you meant
- `!adminannounce "<message>" <voice-channel>` (admins, free) has the bot join the voice channel, read the message aloud through a Wyoming text-to-speech server such as Piper, and leave. Attach an audio file (mp3, ogg, m4a, wav, ...) or a video (its soundtrack plays) instead of the message and it plays that, up to ten minutes; a YouTube link works the same way (yt-dlp keeps itself current: updated daily and after a failed resolve). Add `x<N>` to repeat it up to 50 times (the message times N can't exceed 1000 characters); `!adminannounce stop` cuts a running one short. Leave out the message or the channel and a form asks for it
- `!announce "<message>" <voice-channel> [x<N>]` (alias of `!shop announce`) is the same for everyone else, text only, at 100 coins a character times the repeats — 10,000 at most — confirmed before paying and refunded if nothing played; `!announce stop` cuts your own short. Also in the `!shop` panel, and `!settings shop announce off` takes it off a server's shelf
- Custom per-server counters: `!counter add afk Times gone afk` (pick user-required or optional, number or time), then `!afk @user 1` to count and `!afk @user` / `!afk` to read — `!count afk …` always works, the `!afk` shortcut whenever no real command has that name. Admins write by default; `!counter addperm @user` trusts anyone else

## Quick start (Docker)

You need: a [Discord bot token](https://discord.com/developers/applications) with all three privileged gateway intents switched on (Bot → Presence, Server Members, Message Content — login fails without them), a MariaDB database (empty is fine), and [Ollama](https://ollama.com) running on the host or another machine on your LAN.

```bash
git clone https://github.com/johnhh2/discord-ollama-bot.git
cd discord-ollama-bot
cp .env.example .env       # fill in DISCORD_TOKEN and DB_* values
docker compose up -d
docker compose logs -f
```

That's it — there is no manual schema step. The bot applies versioned, checksummed [SQL migrations](migrations/) at boot, so a fresh database is initialized automatically and upgrades ship with the code.

### Running the published images

The steps above build the bot from source. To run the images CI publishes instead, add the second Compose file (Docker Compose 2.24.4 or newer):

```bash
docker compose -f docker-compose.yml -f docker-compose.images.yml up -d
```

`:latest` is the newest release, so there must be at least one. Set `IMAGE_TAG` (for example `v1.2.0` or `sha-abc1234`) to pin or roll back. Rolling back the image doesn't undo database migrations.

**Auto-updating with Portainer.** On a stack deployed from this Git repository:

1. Add `docker-compose.images.yml` as an additional compose path.
2. Set the repository reference to `refs/heads/deploy`.
3. Turn on GitOps updates with polling.

If the GHCR packages are private, make them public or add a GHCR login under Portainer's registries. To go back to building from source, undo steps 1 and 2.

**Releasing.** Push the commit to `main`, then tag it:

```bash
git tag v1.0.0
git push origin v1.0.0
```

### Running locally (without Docker)

```bash
pip install -r requirements.txt
cp .env.example .env
python main.py
```

## Configuration

All configuration is via environment variables — see [.env.example](.env.example) for the full annotated list. Highlights:

| Variable | Default | Description |
|---|---|---|
| `DISCORD_TOKEN` | — | **Required.** Bot token from the Discord Developer Portal |
| `DB_HOST` / `DB_PORT` / `DB_USER` / `DB_PASSWORD` / `DB_NAME` | — | **Required.** MariaDB connection |
| `BOT_ADMIN_IDS` | — | Comma-separated Discord user IDs granted the `bot_admin` tier |
| `OLLAMA_BASE_URL` | `http://host.docker.internal:11434` | Ollama API endpoint |
| `OLLAMA_MODEL` | `dolphin3:8b` | Default model for `!ask` |
| `SYSTEM_PROMPT` | `You are a helpful assistant.` | Default character prompt |
| `HISTORY_LIMIT` | `20` | Per-channel history depth fed to the model |
| `OLLAMA_NUM_CTX` | `16384` | Ollama context window; must hold the command reference plus the history |
| `ACTIVE_CHANNEL_IDS` | _(all)_ | Channels where the bot replies passively |
| `DISCORD_CLIENT_ID` | — | Only needed for `!botinvitelink` |
| `MC_SERVER_HOST` | _(disabled)_ | Minecraft Bedrock server address for `!mc` + monitoring. Any reachable endpoint works; prefer the **external** address (DDNS/WAN) so ping reflects the route players take. For a same-host server, `host.docker.internal` also works (local-only latency) |
| `MC_SERVER_PORT` | `19132` | Bedrock UDP port |
| `MC_POLL_SECONDS` | `60` | Monitor poll interval (up/down alerts, player-count notices, presence) |
| `MC_SERVER_SHOW_IP` | `false` | Show the server address in `!mc` embeds and monitor alerts (hidden by default) |
| `MC_CONSOLE_HOST` / `MC_CONSOLE_PORT` / `MC_CONSOLE_PASSWORD` | _(disabled)_ / `2222` / — | The Bedrock container's SSH remote console (`ENABLE_SSH=true` on the itzg image; the password is its `RCON_PASSWORD`). Enables the block shop, which each server still has to switch on |
| `VRISING_SERVER_HOST` / `VRISING_QUERY_PORT` | _(disabled)_ / `9877` | V Rising server and its Steam query port. Enables up/down, update and player joined/left notices in the game-servers channel |
| `VRISING_RCON_PORT` | _(unset)_ | For a server not listed on Steam: poll its RCON port instead (online/offline only) |
| `VINTAGESTORY_SERVER_HOST` / `VINTAGESTORY_SERVER_PORT` | _(disabled)_ / `42420` | Vintage Story server. Enables up/down notices in the game-servers channel, plus update notices if the server is listed on the public master list under this address |
| `MC_SERVER_NETWORK` / `VRISING_SERVER_NETWORK` / `VINTAGESTORY_SERVER_NETWORK` | `auto` | Whether each game server shares the bot's internet connection: `same`, `remote`, or `auto` to compare addresses |
| `WYOMING_TTS_HOST` / `WYOMING_TTS_PORT` / `WYOMING_TTS_VOICE` | _(disabled)_ / `10200` / _(server default)_ | A Wyoming text-to-speech server (Piper, for one) as the bot's container sees it. Enables `!adminannounce` and the paid `!shop announce` |
| `COMPOSE_PROFILES=mcp` + `MCP_BEARER_TOKEN` / `MCP_BIND_IP` / `MCP_DB_USER` / `MCP_DB_PASSWORD` | _(off)_ | The read-only MCP sidecar for AI agents on your LAN — see [botmcp/README.md](botmcp/README.md) |
| `NSFW_API_URL` / `NSFW_API_KEY` / `NSFW_API_USER_ID` | _(disabled)_ | Credentials for an NSFW image API, enabling `!nsfw`; servers allow it, restrict it to channels or ban tags with `!settings nsfw` |

## Engineering highlights

The part of the README for people reading this as a portfolio piece.

**More test code than source code.** ~44k lines of source, ~48k lines of tests, 2,500+ test functions. The suite runs against an in-memory SQLite double that speaks the production MariaDB dialect through a translation layer ([tests/fakes/db.py](tests/fakes/db.py)) and a fake `discord` module — so `pytest` needs no token, no database server, and no Ollama, and finishes fast enough to run on every commit.

**Boot-time schema migrations.** Numbered SQL files with per-file sha256 checksums; the runner refuses to boot on gaps, duplicates, or edited history ([src/migrations.py](src/migrations.py)). The test fake builds its schema from the same migration files, so a migration that only works on MariaDB fails in CI before it ever reaches production. Optional paired `.down.sql` files give operators explicit reverts.

**Concurrency discipline.** Discord users can fire the same command from multiple devices before the first invocation finishes. Every gated command follows a documented claim-synchronously-roll-back-on-failure pattern, and the test suite includes interleaving regression tests that force event-loop yields inside the race window to prove the fix.

**Defense in depth in CI.** Every push runs seven gates: `ruff` lint, `gitleaks` full-history secret scan, `bandit` security lint, `pip-audit --strict` against a hash-pinned lockfile, the full test suite, a container build, and a Trivy image scan ([ci.yml](.github/workflows/ci.yml)).

**Hardened runtime.** The container runs with a read-only filesystem, all capabilities dropped, `no-new-privileges`, and a 512 MB memory cap. A loopback-only `/healthz` distinguishes hard dependencies (Discord, DB → 503) from soft ones (Ollama → 200 "degraded"), and `/metrics` exports Prometheus text format.

**Discord's own outages are a hiccup, not a bug.** Every reply and DM retries a 503 from Discord's edge on a short schedule ([src/discord_retry.py](src/discord_retry.py)); one that survives the retries logs a warning and asks the user to try again instead of filing a bug report against whatever command was replying.

**Real production deploys.** Every push to `main` that passes CI publishes the exact images Trivy scanned to GHCR, tagged by commit. A `v*` tag makes them `:latest` and moves the `deploy` branch, which a Portainer stack can poll to pull and restart, so the server needs no inbound ports ([how to deploy from images](#running-the-published-images)).

```mermaid
flowchart LR
    C[push to main] --> CI[GitHub Actions<br/>7 CI gates] --> R[(GHCR images<br/>sha-commit)]
    T[push v* tag] --> CI
    R -->|v* tag only| L[version + latest tags] --> D[deploy branch moves] --> N[Portainer polls it<br/>pulls and restarts]
```

## Project structure

```
src/
├── core.py            # Bot factory, extension loading, level-gate check
├── config.py          # All env vars and tunable constants
├── migrations.py      # Checksummed schema-migration runner (runs at boot)
├── persistence/       # MariaDB-backed save/load layer, split by domain
├── db.py              # aiomysql connection pool
├── ai.py              # Ollama streaming, rate limiting, system prompts
├── permissions.py     # Tier resolution, per-guild overrides
├── economy.py         # Balance, daily reset, savings, jail logic
├── health.py          # /healthz + /metrics (loopback-only aiohttp server)
├── events.py          # Message dispatch, XP, text-effect handlers
├── state.py           # In-memory caches loaded at startup
├── idlerpg.py         # Idle RPG rules as pure functions (every roll takes an rng)
├── panel.py, *_hub.py # Button panels; every click forwards to the typed command
├── cogs/              # 21 command groups (admin, ai, economy, shop, idle, minecraft, …)
├── games/             # Chess (+ engines), blackjack, hangman, ttt/c4, race
└── gambling/          # Slots, flip, scratchoff
migrations/            # Numbered SQL migrations — the schema's source of truth
botmcp/                # Read-only MCP sidecar: its own image, SELECT-only DB account, bearer token
tests/                 # 2,500+ tests, in-memory DB fake, fake discord module
```

For a visual of how the features depend on each other (economy as the hub, the gates every command passes through, which games open threads), open [docs/feature-map.html](docs/feature-map.html) in a browser. It is an interactive dependency map built from the real import graph: hover a node to see what it uses and what uses it.

## Running the tests

```bash
pip install pytest pytest-asyncio
pytest            # no token, DB server, or Ollama required
```

Notable suites: concurrency races ([tests/test_economy_flows.py](tests/test_economy_flows.py), [tests/test_shop.py](tests/test_shop.py)), migration ordering and checksums ([tests/test_migrations.py](tests/test_migrations.py)), downtime recovery for missed scheduled events ([tests/test_downtime.py](tests/test_downtime.py)), chess engine integration ([tests/test_chess_bot.py](tests/test_chess_bot.py)), and Minecraft monitor flap suppression ([tests/test_minecraft.py](tests/test_minecraft.py)).

## License

MIT — see [LICENSE](LICENSE).
