import asyncio
import json
import logging
import time
import uuid

import aiohttp
import discord

from src import state
from src.features import feature_enabled
from src.config import OLLAMA_BASE_URL, OLLAMA_MODEL, OLLAMA_NUM_CTX
from src.helpers import emb, C_RED, _log_audit
from src.economy import (
    add_balance, get_balance,
    get_guild_ask_model, get_guild_roleplay_model,
)
from src.persistence import save_ai_threads
from src.spending import offer_savings, spend


log = logging.getLogger(__name__)

# Global semaphore — only one Ollama request runs at a time to avoid GPU overload.
ollama_semaphore = asyncio.Semaphore(1)

# In-flight AI requests, keyed by request_id. Used by graceful shutdown
# (src/core.py) to wait for streams to finish before closing the DB pool.
_in_flight: set[str] = set()


def new_request_id() -> str:
    """Short correlation ID for one AI request, threaded through logs."""
    return uuid.uuid4().hex[:12]


async def drain_in_flight(timeout: float) -> tuple[int, int]:
    """Wait up to `timeout` seconds for in-flight AI requests to finish.

    Returns (drained, remaining): how many were in-flight at call time,
    and how many were still running when the wait expired (0 if all
    finished). Caller is expected to log the result.
    """
    started_with = len(_in_flight)
    if started_with == 0:
        return 0, 0
    deadline = time.monotonic() + timeout
    while _in_flight and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
    return started_with, len(_in_flight)

# Per-response token cap (~1500 words) and wall-clock timeout for any single
# Ollama call. Both bound how long one user can hold the semaphore.
OLLAMA_NUM_PREDICT = 2048
OLLAMA_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=120)

# Per-user input-token budget. Bucket holds at most TOKEN_BUCKET_MAX tokens
# and refills continuously at 512 tokens / 60 s = ~8.53 tokens/sec. Token
# count is approximated from prompt char length (~4 chars/token).
TOKEN_BUCKET_MAX = 2048
TOKEN_BUCKET_REFILL_PER_SEC = 512 / 60
_user_token_buckets: dict = {}  # user_id -> (tokens_remaining: float, last_update: float)


def _estimate_tokens(messages: list) -> int:
    total_chars = sum(len(m.get("content", "")) for m in messages)
    return max(1, total_chars // 4)


async def check_token_budget_or_notify(ctx, prompt_text: str = "") -> bool:
    """Pre-flight token-budget check for AI commands.

    Sends the rate-limit embed and returns False when the user's bucket
    can't cover what they typed — before the caller deducts the coin cost
    or opens a Discord thread that's about to fail. Returns True when the
    call should proceed; the authoritative spend still happens inside
    `stream_ollama`. Godmode users pass.
    """
    if ctx.author.id in state.godmode_users:
        return True
    cost = max(1, len(prompt_text) // 4)
    available = _peek_token_budget(ctx.author.id)
    if available >= cost:
        return True
    needed = min(cost, TOKEN_BUCKET_MAX) - available
    wait_s = needed / TOKEN_BUCKET_REFILL_PER_SEC
    await ctx.send(embed=emb(
        "⏳ AI Rate Limit",
        f"You've used your AI token budget. Try again in **{wait_s:.0f}s**.\n"
        f"Budget refills at 512 tokens / minute (max {TOKEN_BUCKET_MAX}).",
        C_RED,
    ))
    return False


def _peek_token_budget(user_id: int) -> float:
    """Return the user's current token balance without spending. Used by
    the pre-flight check and the `!ai` status display."""
    if user_id in state.godmode_users:
        return float(TOKEN_BUCKET_MAX)
    now = time.monotonic()
    tokens, last = _user_token_buckets.get(user_id, (float(TOKEN_BUCKET_MAX), now))
    return min(float(TOKEN_BUCKET_MAX), tokens + (now - last) * TOKEN_BUCKET_REFILL_PER_SEC)


def _check_token_budget(user_id: int, cost: int) -> float | None:
    """Refill the user's bucket and try to spend `cost` tokens.

    Returns None if the spend was allowed. Otherwise returns the number of
    seconds the user must wait until the bucket has accumulated enough
    tokens to cover `cost`. Bot-admin godmode users bypass the limit.
    """
    if user_id in state.godmode_users:
        return None
    now = time.monotonic()
    tokens, last = _user_token_buckets.get(user_id, (float(TOKEN_BUCKET_MAX), now))
    tokens = min(float(TOKEN_BUCKET_MAX), tokens + (now - last) * TOKEN_BUCKET_REFILL_PER_SEC)
    if tokens >= cost:
        _user_token_buckets[user_id] = (tokens - cost, now)
        return None
    _user_token_buckets[user_id] = (tokens, now)
    needed = min(cost, TOKEN_BUCKET_MAX) - tokens
    return needed / TOKEN_BUCKET_REFILL_PER_SEC


ASK_SYSTEM_PROMPT = (
    "You are a knowledgeable and helpful assistant. "
    "Answer questions clearly, accurately, and concisely. "
    "Use markdown formatting where it improves readability (e.g. bullet points, code blocks). "
    "If you are uncertain about something, say so. "
    "Do not make up information."
)

STORY_SYSTEM_PROMPT = (
    "You are a creative fiction writer. "
    "When given a topic, characters, or scenario, write an original, self-contained short story "
    "(roughly 400-700 words) with vivid descriptive language, distinct character voices, "
    "and strong narrative momentum. "
    "The story should feel complete — a beginning that hooks the reader, a middle that escalates, "
    "and a satisfying conclusion. "
    "Do not summarize what you are about to write — just write the story."
)

FEATURE_COSTS: dict = {
    "ask": 200,
    "story": 500,
    "continue": 10,
    "roleplay": 500,
    "rpg": 500,
}

_FEATURE_LABELS: dict = {
    "ask": "Asking",
    "story": "Writing a story",
    "continue": "Continuing",
    "roleplay": "Starting a roleplay",
    "rpg": "Starting an RPG adventure",
}


def _cost_for(uid: int, feature: str, guild_id) -> int:
    """What `feature` costs this user here: nothing in godmode, and nothing
    where the server has the economy off — there'd be no way to earn it."""
    if uid in state.godmode_users or not feature_enabled(guild_id, "economy"):
        return 0
    return FEATURE_COSTS.get(feature, 0)


async def enforce_cost(ctx, feature: str) -> bool:
    """Deduct the coin cost for *feature*. Returns True if the user can proceed."""
    uid = ctx.author.id
    cost = _cost_for(uid, feature, ctx.guild.id if ctx.guild else None)
    if cost == 0:
        return True
    if not await offer_savings(ctx, uid, cost):
        return False
    if not await spend(uid, cost):
        label = _FEATURE_LABELS.get(feature, feature.title())
        await ctx.send(embed=emb(
            "💸 Insufficient Funds",
            f"{label} costs **{cost:,} 🪙**. Balance: {await get_balance(uid):,} 🪙",
            C_RED,
        ))
        return False
    log.info(
        "ai_cost_charged",
        extra={"user_id": uid, "feature": feature, "cost": cost},
    )
    return True


async def refund_cost(uid: int, feature: str, guild_id=None) -> None:
    """Refund a charge made by enforce_cost — for requests that produced
    nothing (AI disabled, token budget denied, Ollama offline/errored).
    `guild_id` is where the charge was made: with the economy off there
    was none, and a refund would mint coins."""
    cost = _cost_for(uid, feature, guild_id)
    if cost > 0:
        await add_balance(uid, cost)
        log.info(
            "ai_cost_refunded",
            extra={"user_id": uid, "feature": feature, "cost": cost},
        )


# Called with (message, thread_id) after every streamed answer in a
# registered AI thread — how src/ai_thread_view.py hangs its buttons under
# the latest post without this module knowing about views. Keyed so a cog
# constructed twice (tests) registers once.
THREAD_POST_HOOKS: dict = {}

# guild_id | None -> the command reference (src/command_reference.py), set by
# AICog, which has the bot to read the command tree from. None (no cog
# built) means the prompts go out without it.
COMMAND_REFERENCE_PROVIDER = None

# The AI kinds that answer as the bot itself and so get the reference. A
# story, roleplay or RPG thread is fiction and stays without it.
COMMAND_AWARE_KINDS = ("channel", "ask")


def with_command_reference(system_prompt: str, guild_id: int | None) -> str:
    if COMMAND_REFERENCE_PROVIDER is None:
        return system_prompt
    reference = COMMAND_REFERENCE_PROVIDER(guild_id)
    return f"{system_prompt}\n\n{reference}" if reference else system_prompt


async def check_ollama_connected() -> bool:
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{OLLAMA_BASE_URL}/api/tags",
                timeout=aiohttp.ClientTimeout(total=3),
            ) as resp:
                return resp.status == 200
    except Exception:
        return False


async def list_ollama_models() -> list[str]:
    """Names of the models Ollama has installed, for the model pickers.
    Empty when Ollama is unreachable or answers oddly — the pickers then
    fall back to a typed name."""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{OLLAMA_BASE_URL}/api/tags",
                timeout=aiohttp.ClientTimeout(total=3),
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
    except Exception:
        return []
    names = [m.get("name") for m in data.get("models", []) if isinstance(m, dict)]
    return sorted(n for n in names if isinstance(n, str) and n)


async def keep_typing(channel: discord.abc.Messageable):
    try:
        while True:
            # The discord.py 2.x one-shot form. trigger_typing() was removed in
            # 2.0 — its AttributeError silently killed this task on the first pass.
            await channel.typing()
            await asyncio.sleep(5)
    except asyncio.CancelledError:
        pass


async def stream_ollama(
    session: aiohttp.ClientSession,
    messages: list,
    placeholder: discord.Message,
    model: str = None,
    guild_id: int = None,
    user_id: int = None,
    request_id: str = None,
) -> str:
    from src.metrics import ollama_stream_in_flight, ollama_stream_seconds
    if request_id is None:
        request_id = new_request_id()
    _in_flight.add(request_id)
    ollama_stream_in_flight.set(len(_in_flight))
    try:
        if not state.bot_settings.get("ai_enabled", True):
            log.info(
                "ai_request_denied",
                extra={"request_id": request_id, "user_id": user_id, "reason": "ai_disabled"},
            )
            await placeholder.edit(
                content="",
                embed=emb("🤖 AI Offline", "Passive AI responses are currently disabled.", C_RED)
            )
            return ""
        if user_id is not None:
            wait_s = _check_token_budget(user_id, _estimate_tokens(messages))
            if wait_s is not None:
                log.info(
                    "ai_token_budget_denied",
                    extra={
                        "request_id": request_id, "user_id": user_id,
                        "wait_s": round(wait_s, 1),
                    },
                )
                try:
                    await placeholder.edit(
                        content="",
                        embed=emb(
                            "⏳ AI Rate Limit",
                            f"You've used your AI token budget. Try again in **{wait_s:.0f}s**.\n"
                            f"Budget refills at 512 tokens / minute (max {TOKEN_BUCKET_MAX}).",
                            C_RED,
                        ),
                    )
                except Exception:
                    pass
                return ""
        if model:
            used_model = model
        elif guild_id:
            used_model = get_guild_ask_model(guild_id)
        else:
            used_model = OLLAMA_MODEL
        payload = {
            "model": used_model,
            "messages": messages,
            "stream": True,
            "options": {"num_predict": OLLAMA_NUM_PREDICT, "num_ctx": OLLAMA_NUM_CTX},
        }
        prompt_tokens = _estimate_tokens(messages)
        log.info(
            "ollama_stream_started",
            extra={
                "request_id": request_id, "user_id": user_id, "guild_id": guild_id,
                "model": used_model, "prompt_tokens_est": prompt_tokens,
                "queued": ollama_semaphore.locked(),
            },
        )

        full_response = ""
        last_edit = 0.0
        EDIT_INTERVAL = 0.8

        if ollama_semaphore.locked():
            try:
                await placeholder.edit(content="⏳ Another AI request is running. You're next...")
            except Exception:
                pass

        truncated = False
        t0 = time.monotonic()
        async with ollama_semaphore:
            try:
                async with session.post(
                    f"{OLLAMA_BASE_URL}/api/chat",
                    json=payload,
                    timeout=OLLAMA_REQUEST_TIMEOUT,
                ) as resp:
                    resp.raise_for_status()
                    async for raw_line in resp.content:
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            data = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        token = data.get("message", {}).get("content", "")
                        full_response += token
                        now = time.monotonic()
                        if now - last_edit >= EDIT_INTERVAL and full_response:
                            # Discord's 2000-char cap: show the tail, leaving room for the cursor.
                            display = full_response[-1997:] if len(full_response) > 1997 else full_response
                            try:
                                await placeholder.edit(content=display + "▌")
                                last_edit = now
                            except discord.HTTPException:
                                pass  # harmless — the next edit or finalize() catches up
                        if data.get("done"):
                            break
            except asyncio.TimeoutError:
                truncated = True

        elapsed = time.monotonic() - t0
        elapsed_ms = int(elapsed * 1000)
        if truncated:
            full_response += "\n\n⏱️ *Response cut off after 2 minutes.*"
            ollama_stream_seconds.labels(outcome="timeout").observe(elapsed)
            log.warning(
                "ollama_stream_timeout",
                extra={
                    "request_id": request_id, "user_id": user_id,
                    "elapsed_ms": elapsed_ms, "response_chars": len(full_response),
                },
            )
        else:
            ollama_stream_seconds.labels(outcome="complete").observe(elapsed)
            log.info(
                "ollama_stream_complete",
                extra={
                    "request_id": request_id, "user_id": user_id,
                    "elapsed_ms": elapsed_ms, "response_chars": len(full_response),
                },
            )

        return full_response
    finally:
        _in_flight.discard(request_id)
        ollama_stream_in_flight.set(len(_in_flight))


async def finalize(placeholder: discord.Message, channel: discord.abc.Messageable, text: str):
    # max(…, 1): empty text still yields the one chunk chunks[0] needs.
    chunks = [text[i:i + 2000] for i in range(0, max(len(text), 1), 2000)]
    await placeholder.edit(content=chunks[0])
    for chunk in chunks[1:]:
        await channel.send(chunk)


async def _execute_ollama_stream(
    channel, reply_to, messages, history,
    guild_id=None, model=None, placeholder=None, user_id=None,
    request_id=None, refund_feature=None,
):
    """refund_feature: FEATURE_COSTS key the caller charged via enforce_cost —
    refunded when the request produces nothing (AI disabled, budget denied,
    offline, error). Leave None for uncharged calls (thread follow-ups)."""
    if request_id is None:
        request_id = new_request_id()
    if placeholder is None:
        placeholder = await reply_to.reply("...")
    typing_task = asyncio.create_task(keep_typing(channel))
    author = f"{reply_to.author.display_name} ({reply_to.author.id})"
    command = reply_to.content[:100]

    async def _refund():
        if refund_feature and user_id:
            await refund_cost(user_id, refund_feature, guild_id)

    try:
        async with aiohttp.ClientSession() as session:
            full_response = await stream_ollama(
                session, messages, placeholder,
                guild_id=guild_id, model=model, user_id=user_id,
                request_id=request_id,
            )
        if not full_response:
            # AI disabled or per-user token-budget denial — placeholder
            # already shows the explanation. Drop the unanswered user turn.
            if history and history[-1].get("role") == "user":
                history.pop()
            await _refund()
            return
        history.append({"role": "assistant", "content": full_response})
        state.stats_ai_responses_today += 1
        await finalize(placeholder, channel, full_response)
    except aiohttp.ClientError as e:
        history.pop()
        await _refund()
        _log_audit(author, command, f"Ollama offline: {e}")
        log.warning(
            "ai_request_failed",
            extra={"request_id": request_id, "user_id": user_id, "error": "ollama_offline"},
        )
        await placeholder.edit(content="", embed=emb("", "The AI is currently offline", C_RED))
    except Exception as e:
        history.pop()
        await _refund()
        _log_audit(author, command, f"{type(e).__name__}: {e}")
        log.exception(
            "ai_request_failed",
            extra={"request_id": request_id, "user_id": user_id, "error": type(e).__name__},
        )
        await placeholder.edit(content=f"⚠️ Something went wrong: `{e}`")
    finally:
        typing_task.cancel()


async def respond(
    channel: discord.abc.Messageable,
    user_id: int,
    content: str,
    reply_to: discord.Message,
    system_prompt: str = None,
    guild_id: int = None,
    author_name: str = None,
    refund_feature: str = None,
    placeholder: discord.Message = None,
):
    """placeholder: the message the answer streams into. Left None it is the
    reply to `reply_to` (or, in a thread, a fresh message) — pass one when
    `reply_to` can't be replied to, as with a slash command's synthetic
    Message."""
    from src.helpers import get_system_prompt
    channel_id = channel.id
    request_id = new_request_id()

    # AI thread session (ask, story, roleplay, rpg) — shared per-thread history
    ai_thread = state.ai_threads.get(channel_id)
    if ai_thread is not None:
        history = ai_thread["history"]
        sp = system_prompt or ai_thread.get("system_prompt") or get_system_prompt(channel_id)
        kind = ai_thread["kind"]
        model = (
            get_guild_roleplay_model(guild_id) if guild_id and kind in ("roleplay", "rpg") else None
        )
    else:
        history = state.channel_histories[channel_id]
        sp = system_prompt or get_system_prompt(channel_id)
        kind = "channel"
        model = None

    log.info(
        "ai_request_started",
        extra={
            "request_id": request_id, "user_id": user_id, "guild_id": guild_id,
            "channel_id": channel_id, "kind": kind, "prompt_chars": len(content),
        },
    )

    # Appended per request, never stored in the thread row, so a command
    # added or renamed since the thread opened is reflected on its next turn.
    if kind in COMMAND_AWARE_KINDS:
        sp = with_command_reference(sp, guild_id)

    formatted_content = f"{author_name}: {content}" if author_name else content
    history.append({"role": "user", "content": formatted_content})
    messages = [{"role": "system", "content": sp}] + list(history)

    if placeholder is None and isinstance(channel, discord.Thread):
        placeholder = await channel.send("...")
    await _execute_ollama_stream(
        channel, reply_to, messages, history,
        model=model, guild_id=guild_id, placeholder=placeholder,
        user_id=user_id, request_id=request_id, refund_feature=refund_feature,
    )
    if ai_thread is not None:
        await save_ai_threads()
        if placeholder is not None:
            for hook in list(THREAD_POST_HOOKS.values()):
                try:
                    await hook(placeholder, channel_id)
                except Exception:
                    log.exception("ai_thread_post_hook_failed", extra={"request_id": request_id})
    return placeholder


def _norm_puzzle_answer(s: str) -> str:
    """Normalize a puzzle answer for comparison: lowercase, collapse whitespace."""
    return " ".join(s.lower().split())
