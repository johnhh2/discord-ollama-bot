# Features

Every command is a `!` command. A few are also slash commands and behave the same either way: `/ask`, `/help`, `/balance`, `/savings`, `/profile`, `/streak`, `/bugreport`, `/featurerequest`, `/subscribe` and `/unsubscribe`, plus the private panels `/settings`, `/shop` and `/admin`.

Prices, caps and odds below reflect the current tuning in [src/config.py](../src/config.py) and can change.

## AI chat

- `!ask` starts a conversation in its own thread with its own context. `!continue`, `!tldr`, `!story` and `!roleplay` follow up, summarize, or switch to a persona.
- Each server picks its models, with separate ones per mode (`!model`, `!codingmodel`, `!roleplaymodel`). Run bare, each offers a dropdown of the models Ollama has installed.
- System prompts can be set per channel (`!setprompt`). The bot replies to an @mention in the channels it's allowed in, and each user is rate limited.
- DMs answer commands only; `/ask` is the way to chat there.
- Every `!ask` and @mention answer carries a reference of the bot's commands, built from the command tree on each request, so the model can explain a command and is told never to invent one.
- Replies stream as they generate. A global limit on concurrent generations keeps one GPU from being oversubscribed.

## Chess

`!chess @TheBot 1400` (or `!chessbot 1400`) plays a bot at that strength. A bare `!chessbot` shows your ladder: this lottery's free tickets, your best defeat, first-win bonus progress, and a Play button for the suggested next Elo.

| Requested Elo | Engine behind the board |
|---|---|
| 100–1000 | Maia 1100 blended with calibrated random moves |
| 1100–1900 | [Maia](https://maiachess.com) human-trained networks (one per 100-Elo bin) via lc0 |
| 2000–3190 | Stockfish at native strength |

Ratings are on the Lichess scale, since Maia is trained on Lichess games. Below 2000, pick about 200–400 higher than your chess.com rating; the scales converge above that. The 2000+ tier is approximate, because Stockfish's built-in limiter is calibrated against engines, not people.

PvP takes SAN or UCI moves, with board rendering, threat analysis (`!chessthreats`) and archived games (`!chess view <id>`). `!chess shop` sells piece sets and board themes for the Elo you've beaten rather than coins; `!chess <name>` equips one.

## Economy and casino

- `!daily` rewards with streaks, resetting at 5am Central. `!savings` earns compounding interest, and a price your wallet can't cover offers to take the rest from it; `!pay` sends coins; `!graph` charts balance history.
- **Real estate (`!assets`).** Each property is a unique deed shared across every server. More are released at the daily reset as the economy grows. Deeds pay a share of their price each day, banked with your daily claim, and can be sold to other players, given away (`!give <property> @user`, which asks you to confirm), upgraded, and renamed. A deed's upgrades and name go with it. Where gambling is on, a risky marketing campaign re-rolls a deed's revenue up or down; it stays with the owner and is lost when the deed is sold or given away. A lowball listing gets an instant bank buyback offer.
- **Casino.** `!slots` with a progressive jackpot, `!blackjack`, `!flip` (even money, or a long shot such as `!flip 1:20 2k` for a 5% chance at 20x), `!scratches`, and a monthly `!lottery` drawn on the 1st. Each player gets one lottery ticket per server per day, from the button under their scratchoffs or `!lottery`; beating a chess bot rated 600+ earns free tickets.
- **Gambling threads.** `!session` opens a thread off the game channel where anyone can play `!slots`, `!flip`, `!scratches`, `!blackjack` and `!race`. The thread renames itself after the biggest winner (or biggest loser), at most once every few minutes because Discord rate-limits renames. The owner or an admin closes it with `!stop`.
- **Crime.** `!steal` opens a panel that previews the odds, payout and jail time before you submit. Targets are a player's pocket or a property, which takes two days of its rent and damages it until the owner repairs it (`!assets repair`, or automatically with `!assets autorepair`). There's also `!mug`, co-op `!bankheist`, and `!jail`, `!bail` and `!jailbreak`.
- **Insurance.** Personal insurance refunds part of what crime takes from you; the thief still gets paid. Property insurance pays repair bills, and with a deed's security upgrade sends investigators who raise the thief's arrest odds. Bare `!shop insurance` is a menu; policies renew daily at the reset.
- `!bounty <coins> [duration] <condition>` posts an escrowed reward anyone can claim, with the author accepting or rejecting by DM and a community vote for disputes.
- `!leaderboard`, `!records` and `!economy` give rankings and a server overview.
- **Dailies channel** (`!settings channel dailies`). A self-cleaning channel with one "Claim your dailies" message. Reacting 🗓️ claims the daily and plays your scratchoffs. Once they're revealed, buttons bet the winnings on a flip, slots or a race against the bot, or buy the day's lottery ticket. ⚙️ opens your own settings: reveal cards one at a time (`!daily instant off`), add property rent to the bet (`!daily property on`), or have the day's lottery ticket bought for you (`!daily autoticket on`). Results clear themselves after a few minutes, and big ones stay longer.

## Shop and artifacts

Coins buy Discord effects: nicknames, role creation and colors, channel renames and locks, mock, curse and ragebait text effects, taxing another user, UNO reverse cards, and a message read aloud in a voice channel (`!shop announce`). Social insurance blocks the effects aimed at you. Mock, curse, ragebait and tax can each be bought once a day per buyer.

`!shop` (or the private `/shop`) is one panel: pick a section, then an item. Targets, roles and names come from pickers and forms, and every purchase asks you to confirm. The typed `!shop …` forms still work.

`!artifacts` sells permanent upgrades, unlocked by level and kept across every server: a bail discount, a steal boost, an extra daily scratchoff, an NPC heist partner, a property upgrade discount, and more.

## Games and progression

- `!hangman` (about 7,500 words, rarer words pay more), `!ttt`, `!c4`, `!race` (multiplayer with a shared pot, or against the bot for free), and `!puzzle`.
- Chess, hangman, tic-tac-toe and Connect 4 play out in their own thread, which is renamed with the result and closed when the game ends.
- Per-server XP and levels (`!lvl`, `!levels`, `!profile`) unlock commands as you climb, from savings and roles early on to crime and the pricier properties later.
- **Idle RPG (`!idle`).** In the spirit of the IRC classic: characters level, wander a shared map and fight on their own while you're online. Its gold never converts to or from the bot's coins. It's off until a server sets `!settings channel idle`.

## Game servers

All three post to the channel set with `!settings channel game-servers`.

- **Minecraft Bedrock.** `!mc` shows live status over a RakNet ping: players, latency, version, name and gamemode. The monitor posts up/down alerts, player joined/left notices and update alerts; an update that landed while the bot was down is still announced. `!graph minecraft` charts two weeks of ping with daily player bars. Status needs only the UDP ping, so any reachable Bedrock server works.
- **Minecraft block shop** (`!mc shop`). Off by default; it needs the server's SSH console and `!settings minecraft-shop on`. Players sell ores and building blocks from their inventory for 🟫 blocks, the shop's own currency, and spend them on decorative blocks. Blocks can't be bought with coins, sent or won. The catalog avoids anything farmable and anything that crafts back into a sellable item, so blocks can't be minted. `!mc link <gamertag>` and `!mc verify <code>` connect a Discord account; `!mc blocks` shows the purse.
- **V Rising.** Read over the Steam server query, so it also posts player joined/left notices. For a server not listed on Steam, the bot can check its RCON port instead (online/offline only).
- **Vintage Story.** Online means the game port accepts a connection. The version comes from the public master list, so update notices need the server to be advertised. No player count.
- `!gameservers` shows every configured server; `!vrising` and `!vintagestory` show one. `!settings minecraft-joins off` and `!settings vrising-joins off` drop the joined/left notices.
- The bot's status line rotates through the Minecraft player count, today's scratchoff total and today's lottery sales, each shown only when there's something to show.

When the bot itself loses its connection, those failed checks don't count as servers going down. See [self-hosting](self-hosting.md#when-the-bots-connection-drops).

## Voice announcements

Both need a Wyoming text-to-speech server such as Piper.

- `!adminannounce "<message>" <voice-channel>` (admins, free) has the bot join, read the message aloud and leave. Attach an audio or video file, or give a YouTube link, and it plays that instead, up to ten minutes. Add `x<N>` to repeat it; `!adminannounce stop` cuts it short. Leave out the message or channel and a form asks for it.
- `!announce` (or `!shop announce`) is the same for everyone else, text only, priced per character. It's confirmed before paying and refunded if nothing played; `!announce stop` stops your own. `!settings shop announce off` removes it from a server's shop.

## Administration

- **Permissions.** Four tiers (`everyone`, `server_admin`, `bot_admin`, `global_admin`) set per command in one JSON file, with per-server user overrides via `!setperm`. Overrides can't reach `global_admin`, so commands whose effects outlive a server (balances, global bans) stay with the owners in `BOT_ADMIN_IDS`. Sensitive commands can be hidden, so a denial is silent.
- **Feature switches.** The economy (and gambling, savings, assets, the shop and artifacts under it) and the AI can each be turned off per server with `!settings features`. Off commands refuse, menus stop listing them, and passive behavior stops too. On joining a server the bot asks these as button questions; `!settings setup` asks again.
- **Interest curve.** A bot admin can switch savings interest and property rent to a curve that starts high and falls over time, sized for small, medium or large communities (`!settings interest`).
- **Panels.** `!settings` (or the private `/settings`) is one panel with a category and a setting dropdown; toggles flip on the spot and everything else opens a form. Any settings command run bare opens its own picker. `!admin` (or `/admin`) covers moderation, effects, permission overrides, grants and counters, showing only what your tier allows.
- **Buttons.** Game and AI-thread invites are Accept / Decline, the bank heist lobby is Join / Leave / Start / Cancel, and AI story and roleplay posts carry Continue / Invite / Stop. `!graph` is a panel of every graph, `!wallet` and `!savings` carry Deposit / Withdraw, and bare commands that would print a usage line open a picker or form instead.
- **Moderation.** An audit log of admin actions, per-server and global bans, and a Docker-aware `!restart`.
- **Issue tracking.** `!bugreport` and `!featurerequest` file issues from inside Discord.
- **Voice pings.** `!subscribe <voice-channel>` DMs you when that channel goes from empty to active; `!unsubscribe` stops it.
- **Counters.** `!counter add afk Times gone afk` creates a per-server counter, then `!afk @user 1` counts and `!afk @user` reads. `!count afk …` always works. Admins write by default; `!counter addperm @user` trusts others.
