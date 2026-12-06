# Self-hosting

The [README](../README.md#run-it-yourself) covers the basic setup. This page lists every setting and how the optional integrations work. To run the published images or auto-update through Portainer, see [deploying](deploying.md).

## Settings

Everything is configured with environment variables. Copy `.env.example` to `.env` as a starting template. In Portainer, set them in the stack's environment instead, since a variable only in `.env` doesn't reach the container there.

### Core

| Variable | Default | Description |
|---|---|---|
| `DISCORD_TOKEN` | — | **Required.** Bot token from the Developer Portal |
| `DB_HOST` / `DB_PORT` / `DB_USER` / `DB_PASSWORD` / `DB_NAME` | — | **Required.** MariaDB connection |
| `BOT_ADMIN_IDS` | — | Comma-separated Discord user IDs granted the `bot_admin` tier |
| `DISCORD_CLIENT_ID` | — | Only needed for `!botinvitelink` |

### AI

| Variable | Default | Description |
|---|---|---|
| `OLLAMA_HOST_IP` | _(the Docker host)_ | Docker Compose: IP of the machine running Ollama on port 11434. Compose sets `OLLAMA_BASE_URL` from it |
| `OLLAMA_BASE_URL` | `http://host.docker.internal:11434` | Without Docker: the Ollama API endpoint |
| `OLLAMA_MODEL` | `dolphin3:8b` | Default model for `!ask` |
| `SYSTEM_PROMPT` | `You are a helpful assistant.` | Default system prompt |
| `HISTORY_LIMIT` | `20` | Per-channel history depth fed to the model |
| `OLLAMA_NUM_CTX` | `16384` | Context window; must hold the command reference plus the history. Raise it before raising `HISTORY_LIMIT` |
| `ACTIVE_CHANNEL_IDS` | _(all)_ | Channels where the bot replies to an @mention |

### Game servers

| Variable | Default | Description |
|---|---|---|
| `MC_SERVER_HOST` | _(off)_ | Minecraft Bedrock address. Enables `!mc` and the monitor |
| `MC_SERVER_PORT` | `19132` | Bedrock UDP port |
| `MC_POLL_SECONDS` | `60` | Monitor poll interval |
| `MC_SERVER_SHOW_IP` | `false` | Show the address in `!mc` cards and alerts |
| `MC_CONSOLE_HOST` / `MC_CONSOLE_PORT` / `MC_CONSOLE_PASSWORD` | _(off)_ / `2222` / — | The Bedrock container's SSH console. Enables the block shop |
| `VRISING_SERVER_HOST` / `VRISING_QUERY_PORT` | _(off)_ / `9877` | V Rising server and its Steam query port |
| `VRISING_RCON_PORT` | _(unset)_ | Check V Rising's RCON port instead, for a server not listed on Steam |
| `VINTAGESTORY_SERVER_HOST` / `VINTAGESTORY_SERVER_PORT` | _(off)_ / `42420` | Vintage Story server |
| `MC_SERVER_NETWORK` / `VRISING_SERVER_NETWORK` / `VINTAGESTORY_SERVER_NETWORK` | `auto` | Whether each server shares the bot's internet connection: `same`, `remote`, or `auto` to compare addresses |

### Voice announcements

| Variable | Default | Description |
|---|---|---|
| `WYOMING_TTS_HOST` / `WYOMING_TTS_PORT` | _(off)_ / `10200` | Wyoming text-to-speech server (Piper, for one), as the bot's container sees it. Enables `!adminannounce` and `!announce` |
| `WYOMING_TTS_VOICE` | _(server default)_ | One of the server's voices |
| `YTDLP_PATH` | `yt-dlp` | yt-dlp binary for YouTube links. The image sets its own self-updating copy |
| `YTDLP_TMPDIR` | _(process temp)_ | Where yt-dlp unpacks. Must allow executables; the image sets `/run/ytdlp` |

### Deployment and the MCP sidecar

| Variable | Default | Description |
|---|---|---|
| `IMAGE_TAG` | `latest` | Which published image `docker-compose.images.yml` runs; pins or rolls back. See [deploying](deploying.md) |
| `COMPOSE_PROFILES` | _(unset)_ | `mcp` starts the read-only MCP sidecar |
| `MCP_BEARER_TOKEN`, `MCP_BIND_IP`, `MCP_PORT`, `MCP_DB_USER`, `MCP_DB_PASSWORD`, … | — | Sidecar settings. See [botmcp/README.md](../botmcp/README.md) |

## Discord application

Switch on all three privileged intents (Bot → Presence, Server Members, Message Content). Server Members lets name lookups like `!pay <name>` work, Presence lets the idle RPG see who's online, and login fails if any of them is off.

## Minecraft

Status needs only the Bedrock UDP ping, so any reachable server works, such as an [itzg/minecraft-bedrock-server](https://github.com/itzg/docker-minecraft-bedrock-server) container. Use the external address players connect with (a DDNS name or WAN IP) so `!mc` latency measures their route. Without NAT loopback on your router, use `host.docker.internal` and accept local-only latency.

The block shop sends commands over the itzg image's SSH console. Set `ENABLE_SSH=true` on the Bedrock container, point `MC_CONSOLE_HOST` at it, and use its `RCON_PASSWORD` as `MC_CONSOLE_PASSWORD`. The shop is still off in every server until `!settings minecraft-shop on`.

## V Rising

The bot reads the Steam server query (the `QueryPort` in `ServerHostSettings.json`), which gives the player count and join notices. That only answers while the server is listed on Steam. To stay unlisted, enable RCON in `ServerHostSettings.json` and set `VRISING_RCON_PORT`; the bot then checks only that the port accepts a connection, so there are no players, join notices or update alerts. It never sends the RCON password.

## Vintage Story

Vintage Story has no query protocol, so online means the game port accepts a connection. The version comes from the public master list, so update notices need `AdvertiseServer` on and `VINTAGESTORY_SERVER_HOST` set to the address the server advertises.

## When the bot's connection drops

- Server checks that fail while the bot is offline, or while a server's hostname won't resolve, are ignored. They don't post offline alerts or count against uptime.
- After an outage of five minutes or more, servers that share the bot's connection get one "Internet Connection Restored" summary instead of separate alerts, with how long it was down and each server's status. Servers on other networks only post if something changed.
- Shared servers are detected by comparing addresses. If that guesses wrong (a VPN or CGNAT, for example), set the `*_SERVER_NETWORK` variables to `same` or `remote`.
- For 15 minutes after reconnecting, it takes more failed checks in a row to post an offline alert.
- Notices Discord couldn't accept are retried until delivered, unless the bot restarts first. Player joined/left notices aren't retried.

## Voice announcements

Set `WYOMING_TTS_HOST` to a Wyoming server such as Piper. Opus and ffmpeg are already in the image. YouTube links go through the standalone yt-dlp binary, which updates itself daily and after a failed lookup, kept in the `ytdlp` volume.

## Running without Docker

```bash
pip install -r requirements.txt
cp .env.example .env
python main.py
```

MariaDB is still required. Voice announcements also need ffmpeg and libopus on the host, and yt-dlp on `PATH` for YouTube links.
