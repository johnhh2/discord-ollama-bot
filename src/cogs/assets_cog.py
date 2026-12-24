"""!assets — the real-estate property system.

Browse the catalog, buy unique bot-wide deeds from the bank, list them for
sale at any price on the global marketplace (cross-server: a deed listed in
one guild can be bought from any other), give them away (`!assets gift`,
which `!give <property>` forwards to), and earn daily revenue that is
banked automatically with the owner's daily claim (see src/properties.py
and the property-revenue hook in events.claim_daily).

Race safety: buying claims the deed in state.property_owners synchronously
BEFORE the charge await and rolls back on failure — two concurrent buyers
of one unique deed is exactly the race AGENTS.md warns about.
"""
import logging
import time

import discord
from discord.ext import commands

from src.helpers import (
    emb, C_GREEN, C_RED, C_GOLD, C_PURPLE,
    is_wallet_share, parse_amount, parse_int_amount, send_ephemeral, shop_charge,
    announce_record, resolve_member, _USER_TOKEN_RE,
)
from src.economy import add_balance, add_guild_house, _ensure_user, get_balance, get_insurance_tier, get_insurance_expiry
from src.properties import (
    PROPERTIES, PROPERTIES_BY_ID, PROPERTY_SALE_FEE_PCT, max_owned, released_properties,
    PROPERTY_UPGRADES, PROPERTY_SECURITY_UPGRADES, SECURITY_MIN_TIER, PROPERTY_BANK_BUYBACK_PCT,
    live_upgrade_types, upgrade_types_for, has_upgrade, can_buy_upgrade,
    GAMBLE_MIN_PCT, GAMBLE_MAX_PCT, GAMBLE_NAME, gamble_cost, gamble_outcome, roll_gamble, sale_row,
    find_property, is_released, is_retired, owned_properties, owned_property_count,
    portfolio_value, portfolio_daily_revenue, accrual_cap,
    pending_property_revenue, property_value, property_daily_revenue,
    bank_buyback_offer, gift_start,
)
from src.artifacts import has_upgrade_discount, property_upgrade_cost
from src import global_events
from src.features import feature_enabled
from src.rate_curves import property_pct_text
from src.confirm_view import confirm_choice, confirm_prompt, confirm_purchase, price_changed
from src.persistence import save_economy, save_property_owner, delete_property_owner, try_set_record
from src.property_repair import auto_repair, auto_repair_on
from src.settings_views import FormChoice, open_forms, pick_from_list
from src.pickers import pick_one_user
from src.spending import savings_needed, spendable
from src import property_theft, state


def _owner_row(pid: str) -> dict | None:
    return state.property_owners.get(pid)


def gambling_here(guild) -> bool:
    """Whether the gamble upgrade is on sale here (always in DMs)."""
    return feature_enabled(guild.id if guild else None, "gambling")


def _pct(p: int) -> str:
    return f"+{p}%" if p >= 0 else f"−{-p}%"


def _gamble_note(row: dict) -> str:
    if not has_upgrade(row, "gamble"):
        return ""
    return f"\n🎲 Your {GAMBLE_NAME.lower()} ({_pct(row['gamble_pct'])}) is lost when it sells."


def _sale_notes(pid: str, row: dict) -> str:
    """What a bank-sale prompt warns about, below the price."""
    retired = ("\n🚫 The bank has stopped selling this property: sold back, it leaves the market for good."
               if is_retired(pid) else "")
    return _gamble_note(row) + retired


# Type words players can type; "marketing" and "campaign" name the gamble.
_TYPE_WORDS = {"revenue": "revenue", "security": "security",
               "marketing": "gamble", "campaign": "gamble", "gamble": "gamble"}
_TYPE_TITLES = {"revenue": "Revenue", "security": "Security", "gamble": GAMBLE_NAME}


def _reads_as_price(word: str) -> bool:
    return is_wallet_share(word) or parse_int_amount(word) is not None


# Typed in place of a price: sell to the bank now instead of listing.
BANK_WORD = "bank"


def split_sale(args: tuple[str, ...], uid: int) -> tuple[str, str | None]:
    """`!assets sell` words as (name, price), the price being an amount or
    `BANK_WORD`. The last word is the price
    only when what is left names a property and the whole text isn't a deed
    of `uid`'s own, so a name typed with no price isn't cut short. With no
    property either way, a price-like last word still comes off the name the
    error shows."""
    whole, rest, last = " ".join(args), " ".join(args[:-1]), args[-1]
    named = bool(rest) and find_property(rest) is not None
    whole_prop = find_property(whole)
    owns_whole = whole_prop is not None and (_owner_row(whole_prop["id"]) or {}).get("owner_id") == uid
    if named and (_reads_as_price(last) or last.lower() == BANK_WORD) and not owns_whole:
        return rest, last
    if whole_prop is not None:
        return whole, None
    if named or (rest and _reads_as_price(last)):
        return rest, last
    return whole, None


def _reads_as_amount(word: str) -> bool:
    """A coin amount, which a bare user id is not."""
    return _reads_as_price(word) and not _USER_TOKEN_RE.fullmatch(word)


def split_gift(words: tuple[str, ...], uid: int, *, payable: bool = False) -> tuple[str, str | None] | None:
    """Words naming a property and maybe who gets it, either way round, as
    (name, who); None when they name no property. The whole text is tried
    first, so a name isn't cut short, and a deed of `uid`'s own wins.

    `payable` is `!give`, whose words may be `<user> <amount>` instead: there
    an amount is never a name or a user, and someone else's deed gives way
    to a payment, so a business renamed "bob 5k" can't take over
    `!give bob 5k`."""
    splits = [(" ".join(words), None)]
    if len(words) > 1:
        splits += [(" ".join(words[:-1]), words[-1]), (" ".join(words[1:]), words[0])]
    named = [(name, who) for name, who in splits if find_property(name) is not None]
    if payable:
        named = [(name, who) for name, who in named
                 if not _reads_as_amount(name) and not (who and _reads_as_amount(who))]
    for name, who in named:
        if (_owner_row(find_property(name)["id"]) or {}).get("owner_id") == uid:
            return name, who
    if not named or (payable and len(words) > 1 and _reads_as_amount(words[1])):
        return None
    return named[0]


def gift_terms(prop: dict, row: dict, recipient, now: float) -> str:
    """The gift prompt's body: what goes with the deed and what doesn't."""
    from src.economy import gameplay_day
    pid = prop["id"]
    goes = []
    if row.get("upgraded"):
        up_name, _, up_boost = PROPERTY_UPGRADES[pid]
        goes.append(f"⭐ **{up_name}** (+{up_boost}% revenue)")
    if row.get("secured"):
        goes.append("🛡️ **Security**")
    if row.get("custom_name"):
        goes.append(f"the name **{row['custom_name']}**")
    lines = [
        f"Give {_fmt_prop(prop, row)} to **{recipient.display_name}** for free. **This can't be undone.**",
        "",
        "**Goes with it:** " + (", ".join(goes) if goes else "nothing extra; it has no upgrades or custom name"),
    ]
    if has_upgrade(row, "gamble"):
        lines.append(f"**Doesn't go with it:** your 🎲 {GAMBLE_NAME}, {gamble_label(row['gamble_pct'])}. "
                     "It is lost, as in a sale.")
    if row.get("list_price"):
        lines.append(f"🏷️ Its market listing at **{row['list_price']:,} 🪙** is removed.")
    if property_theft.is_damaged(row):
        lines.append(f"🔧 It's damaged; the **{property_theft.repair_split(row)[1]:,} 🪙** repair becomes theirs.")
    earns = property_daily_revenue(pid, sale_row(row), current=True)
    paid = gift_start(row, now) > now
    lines.append(f"**Value:** {property_value(pid, row):,} 🪙 • it earns them **{earns:,} 🪙/day**"
                 + (", from the next daily reset (today's rent on it is already paid)." if paid else "."))
    paid_at = float(state.economy["users"].get(str(row["owner_id"]), {}).get("property_paid_at", 0.0) or 0.0)
    if not paid and (not paid_at or gameplay_day(paid_at) < gameplay_day(now)):
        lines.append("⚠️ You haven't claimed your daily today, so the rent it owes you is lost. Claim first to keep it.")
    return "\n".join(lines)


def gamble_label(pct: int) -> str:
    """The asset card's word for a roll: 🏚️ **Devastated** (−82%)."""
    emoji, label, _ = gamble_outcome(pct)
    return f"{emoji} **{label}** ({_pct(pct)})"


def gamble_headline(pct: int) -> str:
    """The upgrade info's and result's headline for a roll."""
    emoji, _, headline = gamble_outcome(pct)
    return f'{emoji} *"{headline}"* ({_pct(pct)})'


def gamble_warning(pid: str, row: dict) -> str:
    """The gamble's risk notice. Embed text can't be coloured, so a diff block
    shows the downside red on desktop; the warning signs and bold disclaimer
    carry it on mobile, which doesn't colour code."""
    low = property_daily_revenue(pid, {**row, "gamble_pct": GAMBLE_MIN_PCT}, current=True)
    high = property_daily_revenue(pid, {**row, "gamble_pct": GAMBLE_MAX_PCT}, current=True)
    now = property_daily_revenue(pid, row, current=True)
    return (
        "```diff\n"
        f"- ⚠️ RISK: revenue can DROP by up to {-GAMBLE_MIN_PCT}% of base, to {low:,}/day\n"
        f"+ or rise by up to {GAMBLE_MAX_PCT}% of base, to {high:,}/day\n"
        "```"
        "⚠️ **The outcome is random and can be NEGATIVE or POSITIVE. "
        f"A bad roll lowers your income (now {now:,} 🪙/day) until you re-roll or sell.** ⚠️\n"
        + (f"It **replaces** your current roll of **{_pct(row['gamble_pct'])}**. "
           if has_upgrade(row, "gamble") else "")
        + f"No refunds. You can re-run it until a roll hits {_pct(GAMBLE_MAX_PCT)}. It adds nothing to the "
        "property's value and is lost when the property is sold, even to the bank."
    )


def _upgrade_discount_source(uid: int) -> str:
    """What cuts this buyer's upgrade prices: 'your artifact', today's sale, or both."""
    who = ["your artifact"] if has_upgrade_discount(uid) else []
    if global_events.active("upgrade_sale"):
        who.append(f"today's {global_events.label('upgrade_sale')}")
    return " and ".join(who) or "a discount"


def _fmt_prop(p: dict, row: dict = None) -> str:
    """Display label for a property. A renamed business shows its custom
    name with the catalog name in parentheses so it stays recognizable."""
    if row is None:
        row = state.property_owners.get(p["id"])
    custom = row.get("custom_name") if row else None
    if custom:
        return f"{p['emoji']} **{custom}** ({p['name']})"
    return f"{p['emoji']} **{p['name']}**"


def buyable_properties(uid: int, tier: int | None = None) -> list[tuple[str, str, str, str]]:
    """What the market dropdown offers: (pid, label, detail, name) for every
    bank-owned deed and player listing, in catalog order."""
    from src.level_unlocks import user_global_display_level
    lvl = user_global_display_level(uid)
    out = []
    for p in released_properties():
        if tier is not None and p["tier"] != tier:
            continue
        row = _owner_row(p["id"])
        if row is None:
            detail = f"{p['cost']:,} coins"
        elif row.get("list_price"):
            detail = f"Listed at {row['list_price']:,} coins"
            row = sale_row(row)
        else:
            continue
        detail += f" • {property_daily_revenue(p['id'], row, current=True):,}/day • Tier {p['tier']}"
        if lvl < p["level"]:
            detail += f" • 🔒 level {p['level']}"
        out.append((p["id"], f"{p['emoji']} {p['name']}", detail, p["name"]))
    return out


def owned_rows(uid: int) -> list[tuple[str, str, str]]:
    """The manage dropdown: (pid, label, detail) for each deed `uid` owns."""
    out = []
    for p in owned_properties(uid):
        row = _owner_row(p["id"])
        detail = f"{property_value(p['id'], row):,} coins • {property_daily_revenue(p['id'], row, current=True):,}/day"
        if row.get("list_price"):
            detail += f" • listed at {row['list_price']:,}"
        if property_theft.is_damaged(row):
            detail += " • 🔧 damaged"
        out.append((p["id"], f"{p['emoji']} {row.get('custom_name') or p['name']}", detail))
    return out


class AssetsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    # ── !assets (group) ───────────────────────────────────────────────────
    @commands.group(
        name="assets",
        aliases=["property", "properties", "asset", "realestate", "investment", "investments"],
        invoke_without_command=True,
    )
    async def cmd_assets(self, ctx: commands.Context, target: discord.Member = None):
        """Portfolio view: own by default, someone else's via !assets @user."""
        from src.assets_view import AssetsView
        member = target or ctx.author
        await _ensure_user(member.id)
        if member.id != ctx.author.id:
            await send_ephemeral(ctx, embed=self.portfolio_embed(member))
            return
        view = AssetsView(self, ctx.author, mode="home", home=True)
        view.message = await send_ephemeral(ctx, embed=self.portfolio_embed(member), view=view)

    @staticmethod
    def owner_row(pid: str) -> dict | None:
        return _owner_row(pid)

    def portfolio_embed(self, member) -> discord.Embed:
        uid = member.id
        props = owned_properties(uid)
        if not props:
            desc = (
                f"**{member.display_name}** doesn't own any properties yet.\n\n"
                f"*Properties pay **{property_pct_text()} of their price per day**, banked automatically "
                f"with your daily claim. Own up to **{max_owned()}**.*"
            )
            return emb("🏘️ Real Estate", desc, C_PURPLE)

        lines = []
        for p in props:
            pid = p["id"]
            row = _owner_row(pid)
            listed = f" • 🏷️ listed at **{row['list_price']:,} 🪙**" if row.get("list_price") else ""
            if property_theft.is_damaged(row):
                listed += " • 🔧 damaged"
            # One deed-bound upgrade per type on sale — (n/n) means all bought;
            # the campaign shows as its label. Names/costs live in `!assets upgrade`.
            kinds = upgrade_types_for(pid)
            built = sum(1 for k in kinds if has_upgrade(row, k))
            up_count = f"({built}/{len(kinds)})"
            if has_upgrade(row, "gamble"):
                up_count += " " + gamble_label(row["gamble_pct"])
            lines.append(
                f"{_fmt_prop(p, row)} {up_count} — {property_value(pid, row):,} 🪙 • "
                f"{property_daily_revenue(pid, row, current=True):,} 🪙/day{listed}"
            )
        pending = pending_property_revenue(uid)
        cap = accrual_cap(uid)
        banked = int(state.economy["users"].get(str(uid), {}).get("property_revenue_total", 0) or 0)
        lines.append("")
        lines.append(f"**Portfolio value:** {portfolio_value(uid):,} 🪙 ({len(props)}/{max_owned()} properties)")
        lines.append(f"**Daily revenue:** {portfolio_daily_revenue(uid):,} 🪙/day — one full day with every daily claim")
        lines.append(
            f"**Missed-day bank:** {pending:,} / {cap:,} 🪙 — a day's revenue per skipped claim, "
            "paid on top of your next one"
        )
        lines.append(f"**Revenue banked (lifetime):** {banked:,} 🪙")
        if property_theft.damaged_deeds(uid):
            lines.append(f"🔧 Damaged properties earn {property_theft.DAMAGE_PCT}% less until repaired — `!assets repair`.")
        lines.append(f"**Auto-repair:** {'on' if auto_repair_on(uid) else 'off'} — `!assets autorepair`")
        return emb(f"🏘️ {member.display_name}'s Real Estate", "\n".join(lines), C_PURPLE)

    def manage_embed(self, member, pid: str | None) -> discord.Embed:
        if not owned_properties(member.id):
            return emb("🛠️ Manage Properties", "You don't own any properties.", C_PURPLE)
        if pid is None or _owner_row(pid) is None or _owner_row(pid)["owner_id"] != member.id:
            return emb("🛠️ Manage Properties", "Pick one of your properties below.", C_PURPLE)
        prop = PROPERTIES_BY_ID[pid]
        row = _owner_row(pid)
        up_name, up_cost, up_boost = PROPERTY_UPGRADES[pid]
        upgrade = (f"⭐ **{up_name}** built (+{up_boost}% revenue)" if row.get("upgraded") else
                   f"**{up_name}**: {property_upgrade_cost(member.id, up_cost):,} 🪙 for +{up_boost}% revenue")
        listing = f"🏷️ Listed at **{row['list_price']:,} 🪙**" if row.get("list_price") else "Not listed"
        lines = [
            f"**Value:** {property_value(pid, row):,} 🪙",
            f"**Revenue:** {property_daily_revenue(pid, row, current=True):,} 🪙/day",
            f"**Revenue upgrade:** {upgrade}",
        ]
        if "security" in upgrade_types_for(pid):
            lines.append(f"**Security:** {self._upgrade_line(member.id, pid, row, 'security')[0]}")
        gambling = gambling_here(getattr(member, "guild", None))
        if has_upgrade(row, "gamble"):
            reroll = (" · re-roll with `!assets upgrade marketing`" if gambling and can_buy_upgrade(row, "gamble")
                      else "")
            lines.append(f"**{GAMBLE_NAME}:** {gamble_label(row['gamble_pct'])} of base revenue, lost if sold{reroll}")
        elif gambling:
            lines.append(f"**{GAMBLE_NAME}:** {self._upgrade_line(member.id, pid, row, 'gamble')[0]}")
        lines.append(f"**Market:** {listing}")
        if property_theft.is_damaged(row):
            covered, share = property_theft.repair_split(row)
            cover = f", insurance pays {covered:,} 🪙" if covered else ""
            lines.append(f"**Damage:** 🔧 robbed <t:{int(row['damaged_at'])}:R>, income −{property_theft.DAMAGE_PCT}% "
                         f"until repaired. Repair: **{share:,} 🪙**{cover}.")
        return emb(f"🛠️ {_fmt_prop(prop, row)}", "\n".join(lines), C_PURPLE)

    # ── !assets browse / market (combined catalog + listings view) ────────
    @cmd_assets.command(name="browse", aliases=["market", "catalog", "shop", "listings", "forsale", "list"],
                        help="Properties for sale from the bank and from players, optionally one tier (1-5)")
    async def assets_browse(self, ctx: commands.Context, tier: int = None):
        from src.assets_view import AssetsView
        embed = self.browse_embed(ctx.author.id, tier)
        if embed is None:
            await ctx.send(embed=emb("🏘️ Real Estate", f"No tier `{tier}` — tiers are 1–5.", C_RED))
            return
        view = AssetsView(self, ctx.author, mode="browse", tier=tier)
        view.message = await send_ephemeral(ctx, embed=embed, view=view)

    def browse_embed(self, uid: int, tier: int | None = None) -> discord.Embed | None:
        """The market list, or None for a tier with nothing in the catalog."""
        from src.level_unlocks import user_global_display_level
        # Deeds are bot-wide, so the gate is the global level too.
        lvl = user_global_display_level(uid)
        # Only what can be bought (bank-owned deeds and player listings), under
        # the catalog name: no owners, custom names or upgrade stars.
        tiers: dict[int, list[str]] = {}
        levels: dict[int, int] = {}
        for p in released_properties():
            if tier is not None and p["tier"] != tier:
                continue
            levels[p["tier"]] = p["level"]
            entries = tiers.setdefault(p["tier"], [])
            row = _owner_row(p["id"])
            label = f"{p['emoji']} **{p['name']}**"
            rev = property_daily_revenue(p["id"], row and sale_row(row), current=True)
            if row is None:
                entry = f"{label} — **{p['cost']:,} 🪙** • {rev:,} 🪙/day"
                if lvl < p["level"]:
                    entry = f"~~{entry}~~ 🔒"
            elif row.get("list_price"):
                entry = f"{label} — 🏷️ **{row['list_price']:,} 🪙** • {rev:,} 🪙/day"
            else:
                continue
            entries.append(entry)
        lines = []
        for t, entries in tiers.items():
            if lines:
                lines.append("")
            lines.append(f"**Tier {t}** *(level {levels[t]}+)*")
            lines += entries or ["*Sold out.*"]
        if not tiers:
            return None
        footer = (
            f"\n\nEvery property is unique — one owner across all servers; 🏷️ marks "
            f"player listings, buyable from any server. "
            f"Own up to **{max_owned()}**; revenue is {property_pct_text()} of price per day, "
            "banked with your daily claim. Pick a tier and a property below, then press **Buy**."
        )
        # Discord caps a description at 4096; the released pool can outgrow it.
        cut = 0
        while len("\n".join(lines)) + len(footer) > 3900:
            lines.pop()
            cut += 1
        if cut:
            lines.append(f"*…and {cut} more lines. `!assets browse <tier>` shows one tier.*")
        return emb("🏘️ Real Estate — Catalog & Market", "\n".join(lines) + footer, C_PURPLE)

    # ── !assets buy ───────────────────────────────────────────────────────
    @cmd_assets.command(name="buy", aliases=["purchase"],
                        help="Buy a property from the bank or a player listing", usage="<name>")
    async def assets_buy(self, ctx: commands.Context, *, name: str = None):
        from src.assets_view import AssetsView
        from src.level_unlocks import user_global_display_level
        prop = find_property(name) if name else None
        if prop is None:
            # No name, or one that matched nothing: offer the market dropdown.
            notice = (emb("❌ Unknown Property", f"No property called `{name}`. Pick a tier and a property below.", C_RED) if name
                      else emb("🏘️ Buy a Property", "Pick a tier and a property below, then press **Buy**.", C_PURPLE))
            view = AssetsView(self, ctx.author, mode="browse", notice=notice)
            view.message = await ctx.send(embed=notice, view=view)
            return
        uid = ctx.author.id
        await _ensure_user(uid)
        lvl = user_global_display_level(uid)
        if lvl < prop["level"]:
            await ctx.send(embed=emb("🔒 Level Locked", f"{_fmt_prop(prop)} unlocks at **global Level {prop['level']}** (your highest level in any server) — you're Level {lvl}.", C_RED))
            return

        pid = prop["id"]
        row = _owner_row(pid)
        if row is not None and row["owner_id"] == uid:
            await ctx.send(embed=emb("🔒 Already Owned", f"You already own {_fmt_prop(prop)}.", C_RED))
            return
        if row is not None and not row.get("list_price"):
            await ctx.send(embed=emb("🔒 Already Owned", f"{_fmt_prop(prop)} is already owned by someone else.", C_RED))
            return
        # Early refusal only. The race-safe gate — cap re-check plus the
        # synchronous deed claim — runs after the confirm wait, in
        # _buy_from_bank / _buy_from_market.
        if owned_property_count(uid) >= max_owned():
            await ctx.send(embed=emb(
                "🏘️ Portfolio Full",
                f"You already own **{max_owned()}** properties — sell one first (`!assets sell <name> <price>`).",
                C_RED,
            ))
            return

        now = time.time()
        if row is None:
            await self._buy_from_bank(ctx, prop, now)
        else:
            await self._buy_from_market(ctx, prop, row, now)

    async def _buy_from_bank(self, ctx, prop: dict, now: float):
        uid = ctx.author.id
        pid = prop["id"]
        cost = prop["cost"]
        # `prop` was resolved before assets_buy's awaits: a retired deed's
        # owner may have sold it to the bank since, which ends it.
        if not is_released(pid):
            await ctx.send(embed=emb("🚫 No Longer Sold", f"The bank has stopped selling {_fmt_prop(prop)}.", C_RED))
            return
        preview_row = {"upgraded": False, "secured": False}
        if not await confirm_purchase(
            ctx, title="🏘️ Buy Property",
            description=(
                f"Buy {_fmt_prop(prop)} from the bank.\n"
                f"It earns **{property_daily_revenue(pid, preview_row, current=True):,} 🪙/day**, banked with your daily claim."
            ),
            cost=cost, payer=ctx.author,
        ):
            return
        # The confirm wait is a long await — re-check the deed and the
        # ownership cap, since a concurrent buyer may have moved first.
        if _owner_row(pid) is not None:
            await ctx.send(embed=emb("🔒 Already Owned", f"{_fmt_prop(prop)} was bought by someone else while you were confirming. You were not charged.", C_RED))
            return
        if owned_property_count(uid) >= max_owned():
            await ctx.send(embed=emb(
                "🏘️ Portfolio Full",
                f"You already own **{max_owned()}** properties — sell one first (`!assets sell <name> <price>`).",
                C_RED,
            ))
            return
        # Claim the deed synchronously, then charge; roll back on failure.
        row = {
            "owner_id": uid, "acquired_at": now, "list_price": None, "listed_at": None,
            "upgraded": False, "secured": False, "gamble_pct": None, "custom_name": None,
        }
        state.property_owners[pid] = row
        if not await shop_charge(ctx, uid, cost):
            state.property_owners.pop(pid, None)
            return
        await save_property_owner(pid, row)
        await ctx.send(embed=emb(
            "🏘️ Property Acquired",
            f"**{ctx.author.display_name}** bought {_fmt_prop(prop)} for **{cost:,} 🪙**!\n"
            f"It earns **{property_daily_revenue(pid, row, current=True):,} 🪙/day**, banked with your daily claim.",
            C_GREEN,
        ))
        await self._offer_records(ctx)

    async def _buy_from_market(self, ctx, prop: dict, row: dict, now: float):
        uid = ctx.author.id
        pid = prop["id"]
        price = int(row["list_price"])
        seller_id = int(row["owner_id"])
        upgraded_note = " (⭐ upgraded)" if row.get("upgraded") else ""
        gamble_note = (f"\n🎲 The seller's {GAMBLE_NAME.lower()} stays with them; that figure is without it."
                       if has_upgrade(row, "gamble") else "")
        if not await confirm_purchase(
            ctx, title="🏘️ Buy Property",
            description=(
                f"Buy {_fmt_prop(prop, row)}{upgraded_note} from <@{seller_id}>.\n"
                f"It earns **{property_daily_revenue(pid, sale_row(row), current=True):,} 🪙/day**, "
                f"banked with your daily claim.{gamble_note}"
            ),
            cost=price, payer=ctx.author,
        ):
            return
        # The confirm wait is a long await — re-check the listing, since the
        # seller may have delisted/repriced or another buyer may have taken it.
        if row.get("owner_id") != seller_id or not row.get("list_price") or int(row["list_price"]) != price \
                or state.property_owners.get(pid) is not row:
            await ctx.send(embed=emb("🏷️ Listing Changed", f"The listing for {_fmt_prop(prop)} changed while you were confirming. You were not charged.", C_RED))
            return
        if owned_property_count(uid) >= max_owned():
            await ctx.send(embed=emb(
                "🏘️ Portfolio Full",
                f"You already own **{max_owned()}** properties — sell one first (`!assets sell <name> <price>`).",
                C_RED,
            ))
            return
        prior = dict(row)
        # Claim the deed synchronously (transfer + delist; the deed-bound
        # upgrades and custom name travel with the business, the gamble
        # doesn't), then charge the buyer; restore the seller's row if the
        # charge fails.
        row.update(owner_id=uid, acquired_at=now, list_price=None, listed_at=None, gamble_pct=None)
        if not await shop_charge(ctx, uid, price, cost_label=f"{price:,}"):
            row.update(prior)
            return
        fee = price * PROPERTY_SALE_FEE_PCT // 100
        payout = price - fee
        await add_balance(seller_id, payout)
        if ctx.guild and fee:
            await add_guild_house(ctx.guild.id, fee)
        await save_property_owner(pid, row)
        upgraded_note = " (⭐ upgraded)" if row.get("upgraded") else ""
        await ctx.send(embed=emb(
            "🏘️ Property Acquired",
            f"**{ctx.author.display_name}** bought {_fmt_prop(prop, row)}{upgraded_note} "
            f"from <@{seller_id}> for **{price:,} 🪙**!\n"
            f"It earns **{property_daily_revenue(pid, row, current=True):,} 🪙/day**, banked with your daily claim.",
            C_GREEN,
        ))
        # Cross-server sale: the seller may not be in this guild, so tell
        # them by DM. Best-effort — a closed-DM seller still gets the coins.
        try:
            seller = self.bot.get_user(seller_id) or await self.bot.fetch_user(seller_id)
            await seller.send(embed=emb(
                "🏷️ Property Sold",
                f"Your {_fmt_prop(prop)} sold for **{price:,} 🪙** — you received "
                f"**{payout:,} 🪙** after the {PROPERTY_SALE_FEE_PCT}% market fee.",
                C_GOLD,
            ))
        except Exception:
            logging.info("[assets] could not DM seller %s about sale of %s", seller_id, pid)
        await self._offer_records(ctx)

    async def _offer_records(self, ctx, member=None):
        """Offer a holder's new totals to the property records (guild only):
        the invoker's, or `member`'s when a gift grew someone else's."""
        if ctx.guild is None:
            return
        member = member or ctx.author
        uid = member.id
        count = owned_property_count(uid)
        if await try_set_record(ctx.guild.id, "total_assets", count, uid, member.display_name):
            await announce_record(ctx.channel, "total_assets", member.display_name, count, holder_id=uid)
        value = portfolio_value(uid)
        if await try_set_record(ctx.guild.id, "highest_property_value", value, uid, member.display_name):
            await announce_record(ctx.channel, "highest_property_value", member.display_name, value, holder_id=uid)

    # ── !assets sell / unlist ─────────────────────────────────────────────
    async def _sell_to_bank(self, ctx: commands.Context, prop: dict, offer: int) -> None:
        """Sell the author's deed to the bank for the `offer` they confirmed.
        The confirm is a long await, so the deed and its offer are checked
        again, then claimed synchronously."""
        uid, pid = ctx.author.id, prop["id"]
        row = _owner_row(pid)
        if row is None or row["owner_id"] != uid:
            await ctx.send(embed=emb("❌ Sale Failed", f"You no longer own {_fmt_prop(prop)}.", C_RED))
            return
        current = bank_buyback_offer(pid, row)
        if current != offer:
            await ctx.send(embed=emb(
                "🏦 Offer Changed",
                f"The bank now offers **{current:,} 🪙** for {_fmt_prop(prop, row)}. "
                "Nothing was sold; sell again at the new offer.", C_RED))
            return
        state.property_owners.pop(pid, None)     # claim, sync
        try:
            await add_balance(uid, offer)
            await delete_property_owner(pid)
        except Exception:
            state.property_owners[pid] = row     # roll back on failure
            raise
        after = ("The bank has stopped selling it, so it's off the market for good." if is_retired(pid)
                 else "It's back on the open market (`!assets browse`).")
        await ctx.send(embed=emb(
            "🏦 Sold to the Bank",
            f"The bank bought {_fmt_prop(prop, row)} for **{offer:,} 🪙**. {after}",
            C_GREEN,
        ))

    @cmd_assets.command(name="sell",
                        help="List a property on the cross-server market, or sell it to the bank instantly for 75% of its value", usage="<name> [price|bank]")
    async def assets_sell(self, ctx: commands.Context, *args):
        if not args:
            await ctx.send(embed=emb(
                "🏷️ Sell a Property",
                "Usage: `!assets sell <property name> [price]` — lists it on the "
                "cross-server market; leave the price out to be asked for it. "
                f"`!assets sell <name> {BANK_WORD}` sells it to the bank now for "
                f"{PROPERTY_BANK_BUYBACK_PCT}% of its value. "
                "`!assets unlist <name>` removes the listing.",
                C_PURPLE,
            ))
            return
        uid = ctx.author.id
        name, price_str = split_sale(args, uid)
        prop = find_property(name)
        if prop is None:
            await ctx.send(embed=emb("❌ Unknown Property", f"No property called `{name}` — see `!assets browse`.", C_RED))
            return
        pid = prop["id"]

        def _mine() -> dict | None:
            row = _owner_row(pid)
            return row if row is not None and row["owner_id"] == uid else None
        if _mine() is None:
            await ctx.send(embed=emb("❌ Not Yours", f"You don't own {_fmt_prop(prop)}.", C_RED))
            return
        if price_str is None:
            from src.assets_view import SALE_PRICE_FIELD, bank_sale_label
            picked = await open_forms(
                ctx, title="🏷️ Sell a Property",
                description=f"What's your asking price for {_fmt_prop(prop, _mine())}?\n"
                            f"Typed: `!assets sell {name} <price>`, or `{BANK_WORD}` as the price "
                            "to sell it to the bank now.",
                choices=(
                    FormChoice("price", "Set a price", (SALE_PRICE_FIELD,), title="Sell a property",
                               style=discord.ButtonStyle.primary),
                    FormChoice(BANK_WORD, bank_sale_label(pid, _mine())),
                ),
            )
            if not picked:
                return
            key, values = picked
            price_str = BANK_WORD if key == BANK_WORD else values["price"]
        if price_str.lower() == BANK_WORD:
            row = _mine()
            if row is None:
                await ctx.send(embed=emb("❌ Not Yours", f"You no longer own {_fmt_prop(prop)}.", C_RED))
                return
            offer = bank_buyback_offer(pid, row)
            if await confirm_prompt(
                ctx,
                title="🏦 Sell to the Bank",
                description=(
                    f"Sell {_fmt_prop(prop, row)} to the bank for **{offer:,} 🪙**? That's "
                    f"{PROPERTY_BANK_BUYBACK_PCT}% of its **{property_value(pid, row):,} 🪙** value, "
                    f"paid instantly with no market fee.{_sale_notes(pid, row)}"
                ),
                payer=ctx.author,
            ):
                await self._sell_to_bank(ctx, prop, offer)
            return
        price = await parse_amount(ctx, price_str)
        if price is None:
            return
        if price <= 0:
            await ctx.send(embed=emb("❌ Invalid Price", "Price must be positive.", C_RED))
            return
        # The form and a percentage price both await: the deed may have sold.
        row = _mine()
        if row is None:
            await ctx.send(embed=emb("❌ Not Yours", f"You no longer own {_fmt_prop(prop)}.", C_RED))
            return

        # A lowball listing (≤75% of the property's value, upgrade included)
        # triggers an instant bank buyback offer at 75% of value — a
        # guaranteed exit with no market fee. Declining lists as normal.
        value = property_value(pid, row)
        offer = bank_buyback_offer(pid, row)
        if int(price) <= value * PROPERTY_BANK_BUYBACK_PCT // 100:
            accepted = await confirm_prompt(
                ctx,
                title="🏦 Bank Offer",
                description=(
                    f"You're listing {_fmt_prop(prop, row)} at **{price:,} 🪙** — at or below "
                    f"**{PROPERTY_BANK_BUYBACK_PCT}%** of its **{value:,} 🪙** value.\n"
                    f"The bank offers **{offer:,} 🪙** ({PROPERTY_BANK_BUYBACK_PCT}% of value) "
                    f"to buy it back instantly, no market fee.{_sale_notes(pid, row)}\n\n"
                    "**Confirm** to sell to the bank now • **Cancel** to list on the market instead."
                ),
                payer=ctx.author,
            )
            if accepted:
                await self._sell_to_bank(ctx, prop, offer)
                return
            # Declined or timed out: list it instead, if it is still ours.
            # The prompt is a long await, and a buyer may have taken it.
            row = _mine()
            if row is None:
                await ctx.send(embed=emb("❌ Sale Failed", f"You no longer own {_fmt_prop(prop)}.", C_RED))
                return

        now = time.time()
        prior = dict(row)
        row["list_price"] = int(price)
        row["listed_at"] = now
        try:
            await save_property_owner(pid, row)
        except Exception:
            row.update(prior)
            raise
        fee = int(price) * PROPERTY_SALE_FEE_PCT // 100
        await ctx.send(embed=emb(
            "🏷️ Listed For Sale",
            f"{_fmt_prop(prop, row)} is now listed at **{price:,} 🪙** on the cross-server market.\n"
            f"You'll receive **{price - fee:,} 🪙** after the {PROPERTY_SALE_FEE_PCT}% market fee. "
            f"It keeps earning revenue for you until it sells.{_gamble_note(row)}",
            C_GREEN,
        ))

    @cmd_assets.command(name="unlist", aliases=["delist"],
                        help="Remove your property's market listing", usage="<name>")
    async def assets_unlist(self, ctx: commands.Context, *, name: str = None):
        if not name:
            await ctx.send(embed=emb("🏷️ Unlist", "Usage: `!assets unlist <property name>`", C_PURPLE))
            return
        prop = find_property(name)
        if prop is None:
            await ctx.send(embed=emb("❌ Unknown Property", f"No property called `{name}` — see `!assets browse`.", C_RED))
            return
        uid = ctx.author.id
        row = _owner_row(prop["id"])
        if row is None or row["owner_id"] != uid:
            await ctx.send(embed=emb("❌ Not Yours", f"You don't own {_fmt_prop(prop)}.", C_RED))
            return
        if not row.get("list_price"):
            await ctx.send(embed=emb("🏷️ Not Listed", f"{_fmt_prop(prop)} isn't listed for sale.", C_PURPLE))
            return
        prior = dict(row)
        row["list_price"] = None
        row["listed_at"] = None
        try:
            await save_property_owner(prop["id"], row)
        except Exception:
            row.update(prior)
            raise
        await ctx.send(embed=emb("🏷️ Unlisted", f"{_fmt_prop(prop, row)} is no longer for sale.", C_GREEN))

    # ── !assets gift ──────────────────────────────────────────────────────
    # A free change of owner, also reached by `!give <property>`. The deed
    # moves as in a market sale (deed-bound upgrades, name and damage go;
    # the listing and the gamble don't), and gift_start keeps one day's rent
    # from being collected by both owners.
    @cmd_assets.command(name="gift", aliases=["give", "transfer"],
                        help="Give one of your properties to another user; its upgrades go with it, a marketing campaign doesn't",
                        usage="<property name> [@user]")
    async def assets_gift(self, ctx: commands.Context, *args):
        uid = ctx.author.id
        words = tuple(str(a) for a in args)
        if not words:
            mine = owned_rows(uid)
            if not mine:
                await ctx.send(embed=emb("🎁 Gift a Property", "You don't own any properties to give.", C_PURPLE))
                return
            picked = await pick_from_list(
                ctx, title="🎁 Gift a Property",
                description="Which property are you giving away?\nTyped: `!assets gift <property name> @user`.",
                options=[(label, pid) for pid, label, _ in mine],
                placeholder="Pick one of your properties…", multi=False,
            )
            if not picked:
                return
            words = (picked[0],)
        split = split_gift(words, uid)
        if split is None:
            # Leave a typed user out of the name the error shows.
            if len(words) > 1 and _USER_TOKEN_RE.fullmatch(words[-1]):
                words = words[:-1]
            elif len(words) > 1 and _USER_TOKEN_RE.fullmatch(words[0]):
                words = words[1:]
            await ctx.send(embed=emb("❌ Unknown Property", f"No property called `{' '.join(words)}` — see `!assets`.", C_RED))
            return
        name, who = split
        prop = find_property(name)
        row = _owner_row(prop["id"])
        if row is None or row["owner_id"] != uid:
            await ctx.send(embed=emb("❌ Not Yours", f"You don't own {_fmt_prop(prop)}.", C_RED))
            return
        if who is not None:
            try:
                recipient = await resolve_member(ctx, who)
            except commands.BadArgument as exc:
                if not getattr(exc, "handled", False):
                    await ctx.send(embed=emb("❌ Unknown User", f"Couldn't find a user called `{who}`.", C_RED))
                return
        elif ctx.guild is None:
            await ctx.send(embed=emb("🎁 Gift a Property", f"Say who gets it: `!assets gift {name} @user`.", C_PURPLE))
            return
        else:
            recipient = await pick_one_user(
                ctx, title="🎁 Gift a Property",
                description=f"Who gets {_fmt_prop(prop, row)}?\nTyped: `!assets gift {name} @user`.",
            )
            if recipient is None:
                return
        await self._gift(ctx, prop, recipient)

    @staticmethod
    def _gift_refusal(uid: int, prop: dict, row: dict | None, recipient) -> discord.Embed | None:
        """Why `uid` can't give this deed to `recipient` right now, or None.
        No awaits: it runs again between the confirm and the claim."""
        from src.level_unlocks import user_global_display_level
        if row is None or row["owner_id"] != uid:
            return emb("❌ Not Yours", f"You don't own {_fmt_prop(prop)}. Nothing was given.", C_RED)
        if recipient.id == uid:
            return emb("❌ Invalid Recipient", f"You already own {_fmt_prop(prop, row)}.", C_RED)
        if getattr(recipient, "bot", False):
            return emb("❌ Invalid Recipient", "Bots can't own property.", C_RED)
        # A gift is held to the buyer's gates, or it would be the way round them.
        lvl = user_global_display_level(recipient.id)
        if lvl < prop["level"]:
            return emb("🔒 Level Locked", f"{_fmt_prop(prop, row)} unlocks at **global Level {prop['level']}**, and "
                                          f"**{recipient.display_name}** is Level {lvl}. Nothing was given.", C_RED)
        if owned_property_count(recipient.id) >= max_owned():
            return emb("🏘️ Portfolio Full", f"**{recipient.display_name}** already owns **{max_owned()}** properties, "
                                            "the most anyone can hold. Nothing was given.", C_RED)
        return None

    async def _gift(self, ctx: commands.Context, prop: dict, recipient):
        uid = ctx.author.id
        pid = prop["id"]
        await _ensure_user(recipient.id)
        row = _owner_row(pid)
        refusal = self._gift_refusal(uid, prop, row, recipient)
        if refusal is not None:
            await ctx.send(embed=refusal)
            return
        shown = dict(row)
        if not await confirm_prompt(
            ctx, title="🎁 Gift a Property", description=gift_terms(prop, row, recipient, time.time()),
            payer=ctx.author, not_yours="Not your gift to confirm.",
        ):
            return
        # The confirm wait is a long await: the deed may have sold, been
        # robbed, listed or upgraded, and the recipient's portfolio filled.
        # Re-check, then move the deed with no await before the save.
        refusal = self._gift_refusal(uid, prop, _owner_row(pid), recipient)
        if refusal is None and (_owner_row(pid) is not row or row != shown):
            refusal = emb("🎁 Gift Changed", f"{_fmt_prop(prop, row)} changed while you were confirming (its listing, "
                                             "upgrades or damage). Nothing was given; give it again to see it as it is now.", C_RED)
        if refusal is not None:
            await ctx.send(embed=refusal)
            return
        now = time.time()
        starts = gift_start(row, now)
        row.update(owner_id=recipient.id, acquired_at=starts, list_price=None, listed_at=None, gamble_pct=None)
        try:
            await save_property_owner(pid, row)
        except Exception:
            row.update(shown)
            raise
        lines = [
            f"**{ctx.author.display_name}** gave {_fmt_prop(prop, row)} to **{recipient.display_name}**.",
            f"It earns them **{property_daily_revenue(pid, row, current=True):,} 🪙/day**, banked with their daily claim"
            + (f", from the next daily reset <t:{int(starts)}:R>." if starts > now else "."),
        ]
        if has_upgrade(shown, "gamble"):
            lines.append(f"🎲 The {GAMBLE_NAME.lower()} ({_pct(shown['gamble_pct'])}) didn't go with it.")
        await ctx.send(recipient.mention, embed=emb("🎁 Property Gifted", "\n".join(lines), C_GREEN),
                       allowed_mentions=discord.AllowedMentions(users=[recipient]))
        await self._offer_records(ctx, recipient)

    # ── !assets upgrade ───────────────────────────────────────────────────
    # Three upgrade types (UPGRADE_TYPES): revenue (PROPERTY_UPGRADES, the
    # row's `upgraded` flag), security (PROPERTY_SECURITY_UPGRADES, `secured`),
    # unsold while SECURITY_UPGRADES_LIVE is False, and the gamble
    # (`gamble_pct`), sold only where gambling is on. A type word picks one;
    # without it, the one the deed still lacks, or a button per type when it
    # lacks several.

    @staticmethod
    def _upgrade_full_cost(pid: str, kind: str) -> int:
        if kind == "gamble":
            return gamble_cost(pid)
        return PROPERTY_UPGRADES[pid][1] if kind == "revenue" else PROPERTY_SECURITY_UPGRADES[pid]

    @staticmethod
    def _security_effect_text(uid: int) -> str:
        tier = get_insurance_tier(uid, "property") if get_insurance_expiry(uid, "property") else None
        have = f"{tier.title()} property insurance" if tier else "no property insurance"
        return (
            "• Thefts on this deed succeed 25% less often.\n"
            "• With property insurance, the alarm also calls the insurer's investigators, "
            "doubling the thief's arrest odds.\n"
            f"You have: 📋 {have}"
        )

    def _upgrade_line(self, uid: int, pid: str, row: dict, kind: str, *, gambling: bool = True) -> tuple[str, bool]:
        """One upgrade's status line for the listing, and whether the price
        shown is discounted (artifact or sale). Without `gambling` a rolled gamble shows
        no re-roll offer."""
        full = self._upgrade_full_cost(pid, kind)
        if kind == "revenue":
            up_name, _, up_boost = PROPERTY_UPGRADES[pid]
            if row.get("upgraded"):
                return f"⭐ **{up_name}** owned (+{up_boost}% revenue)", False
            what = f"**{up_name}**: {{price}} for +{up_boost}% revenue"
        elif kind == "gamble":
            rolled = (f"{gamble_headline(row['gamble_pct'])} of base revenue, lost if sold"
                      if has_upgrade(row, "gamble") else "")
            if not can_buy_upgrade(row, "gamble"):
                return f"{rolled}, the best roll", False
            if not gambling:
                return rolled, False
            what = (f"⚠️ 🎲 **{'Re-run it' if rolled else GAMBLE_NAME}**: {{price}}, **a random {_pct(GAMBLE_MIN_PCT)} "
                    f"to {_pct(GAMBLE_MAX_PCT)} of base revenue — it can LOWER your income** ⚠️")
            if rolled:
                what = f"{rolled} · {what}"
        else:
            if row.get("secured"):
                return "🛡️ **Security** installed", False
            what = "🛡️ **Security**: {price}, thefts succeed 25% less often"
        price = property_upgrade_cost(uid, full)
        price_str = f"~~{full:,}~~ {price:,} 🪙" if price != full else f"{full:,} 🪙"
        return what.format(price=price_str), price != full

    @cmd_assets.command(name="upgrade", aliases=["upgrades"],
                        help="See your properties' upgrades, or buy one for the named property",
                        usage="[revenue|security|marketing] [property name]")
    async def assets_upgrade(self, ctx: commands.Context, *, name: str = None):
        uid = ctx.author.id
        kind = None
        # A leading or trailing type word picks the upgrade, unless the whole
        # text is itself a property's name (a business renamed "Security").
        if name and find_property(name) is None:
            words = name.split()
            if words and words[0].lower() in _TYPE_WORDS:
                kind = _TYPE_WORDS[words.pop(0).lower()]
            elif words and words[-1].lower() in _TYPE_WORDS:
                kind = _TYPE_WORDS[words.pop().lower()]
            name = " ".join(words) or None
        gambling = gambling_here(ctx.guild)
        if kind == "gamble" and not gambling:
            await ctx.send(embed=emb(
                f"🎲 {GAMBLE_NAME}",
                f"Gambling is off in this server, so the {GAMBLE_NAME.lower()} isn't on sale here.",
                C_GOLD,
            ))
            return
        if kind not in (None, "gamble") and kind not in live_upgrade_types():
            await ctx.send(embed=emb(
                "🛡️ Security Upgrades",
                "Security upgrades go on sale when property theft arrives.",
                C_GOLD,
            ))
            return
        if not name:
            await self._upgrade_listing(ctx)
            return

        prop = find_property(name)
        if prop is None:
            await ctx.send(embed=emb("❌ Unknown Property", f"No property called `{name}` — see `!assets browse`.", C_RED))
            return
        pid = prop["id"]
        row = _owner_row(pid)
        if row is None or row["owner_id"] != uid:
            await ctx.send(embed=emb("❌ Not Yours", f"You don't own {_fmt_prop(prop)}.", C_RED))
            return
        if kind is not None and kind not in upgrade_types_for(pid, gambling=gambling):
            await ctx.send(embed=emb(
                "🛡️ No Security Upgrade",
                f"{_fmt_prop(prop, row)} is tier {prop['tier']}; security upgrades start at tier {SECURITY_MIN_TIER}.",
                C_GOLD,
            ))
            return
        if kind is None:
            missing = [t for t in upgrade_types_for(pid, gambling=gambling) if can_buy_upgrade(row, t)]
            if not missing:
                await ctx.send(embed=emb("⭐ Already Upgraded", f"{_fmt_prop(prop, row)} has every upgrade.", C_PURPLE))
                return
            if len(missing) == 1:
                kind = missing[0]
            else:
                sections = []
                for t in missing:
                    section = f"**{_TYPE_TITLES[t]}:** {self._upgrade_line(uid, pid, row, t)[0]}"
                    # The gamble's full warning is left to its red confirm prompt, which follows the pick.
                    if t == "security":
                        section += "\n" + self._security_effect_text(uid)
                    sections.append(section)
                labels = {"revenue": "⭐ Revenue", "security": "🛡️ Security",
                          "gamble": ("⚠️ 🎲 Re-run Campaign (risky)" if has_upgrade(row, "gamble")
                                     else f"⚠️ 🎲 {GAMBLE_NAME} (risky)")}
                kind = await confirm_choice(
                    ctx, title="⭐ Build Upgrade",
                    description=f"Which upgrade for {_fmt_prop(prop, row)}?\n\n" + "\n\n".join(sections),
                    choices=[
                        {"label": f"{labels[t]} — {property_upgrade_cost(uid, self._upgrade_full_cost(pid, t)):,} 🪙",
                         "value": t, "default": t == "revenue",
                         "style": discord.ButtonStyle.danger if t == "gamble" else None}
                        for t in missing
                    ],
                    payer=ctx.author,
                )
                if not kind:
                    return
        await self._buy_upgrade(ctx, prop, row, kind)

    async def _upgrade_listing(self, ctx: commands.Context):
        """Bare `!assets upgrade`: every owned deed's upgrades and prices."""
        uid = ctx.author.id
        props = owned_properties(uid)
        if not props:
            await ctx.send(embed=emb(
                "⭐ Property Upgrades",
                "You don't own any properties yet — see `!assets browse`.\n"
                "Usage: `!assets upgrade <property name>`",
                C_PURPLE,
            ))
            return
        lines = []
        discounted = False
        gambling = gambling_here(ctx.guild)
        for p in props:
            row = _owner_row(p["id"])
            parts = []
            kinds = upgrade_types_for(p["id"], gambling=gambling)
            if has_upgrade(row, "gamble") and "gamble" not in kinds:
                kinds += ("gamble",)
            for kind in kinds:
                line, cut = self._upgrade_line(uid, p["id"], row, kind, gambling=gambling)
                parts.append(line)
                discounted |= cut
            lines.append(f"{_fmt_prop(p, row)} — " + " · ".join(parts))
        if discounted:
            lines.append(f"\nPrices shown are cut by {_upgrade_discount_source(uid)}.")
        lines.append("")
        each = (f"a revenue upgrade, and from tier {SECURITY_MIN_TIER} a security upgrade"
                if "security" in live_upgrade_types() else "one upgrade")
        lines.append(
            f"Each property has {each}; an upgrade's full cost adds to the property's value"
            + (" (discounts don't change that)" if discounted else "")
            + ". `!assets upgrade <name>` to buy."
        )
        if gambling:
            lines.append(
                f"⚠️ **A 🎲 {GAMBLE_NAME.lower()} costs the property's price and can LOWER its revenue** "
                f"({_pct(GAMBLE_MIN_PCT)} to {_pct(GAMBLE_MAX_PCT)} of base). Running it again re-rolls. "
                "It adds nothing to value and is lost when the property is sold."
            )
        await send_ephemeral(ctx, embed=emb("⭐ Property Upgrades", "\n".join(lines), C_PURPLE))

    async def _buy_upgrade(self, ctx: commands.Context, prop: dict, row: dict, kind: str):
        if kind == "gamble":
            await self._buy_gamble(ctx, prop, row)
            return
        uid = ctx.author.id
        pid = prop["id"]
        flag = {"revenue": "upgraded", "security": "secured"}[kind]
        if kind == "revenue":
            up_name, full_cost, up_boost = PROPERTY_UPGRADES[pid]
            label = f"its **{up_name}**"
            what = f"Build the **{up_name}** on {_fmt_prop(prop, row)} — **+{up_boost}%** revenue"
        else:
            full_cost = PROPERTY_SECURITY_UPGRADES[pid]
            label = "security"
            what = f"🛡️ Install security on {_fmt_prop(prop, row)}:\n{self._security_effect_text(uid)}\n\nIts cost"
        if row.get(flag):
            await ctx.send(embed=emb("⭐ Already Upgraded", f"{_fmt_prop(prop, row)} already has {label}.", C_PURPLE))
            return
        # Charge the discounted price; property_value still folds in
        # the full catalog cost, so the discount can't be sold back to the bank.
        up_cost = property_upgrade_cost(uid, full_cost)
        discount_note = (
            f" — {_upgrade_discount_source(uid)} cut it from {full_cost:,} 🪙 to {up_cost:,} 🪙"
            if up_cost != full_cost else ""
        )
        joiner = " folds" if kind == "security" else ", its full cost folds"
        if not await confirm_purchase(
            ctx, title="⭐ Build Upgrade",
            description=f"{what}{joiner} into the value{discount_note}.",
            cost=up_cost, payer=ctx.author,
        ):
            return
        # The confirm wait is a long await — re-check ownership and the
        # upgrade flag, since the deed may have sold (or a concurrent upgrade
        # landed) during the prompt.
        if row.get("owner_id") != uid or state.property_owners.get(pid) is not row:
            await ctx.send(embed=emb("❌ Not Yours", f"You no longer own {_fmt_prop(prop)}. You were not charged.", C_RED))
            return
        if row.get(flag):
            await ctx.send(embed=emb("⭐ Already Upgraded", f"{_fmt_prop(prop, row)} already has {label}.", C_PURPLE))
            return
        if property_upgrade_cost(uid, full_cost) != up_cost:
            await ctx.send(embed=price_changed("That upgrade", property_upgrade_cost(uid, full_cost)))
            return
        # Gate-and-claim: set the flag synchronously before the charge so a
        # concurrent second !assets upgrade sees the claim and bails instead
        # of double-charging.
        row[flag] = True
        if not await shop_charge(ctx, uid, up_cost):
            row[flag] = False
            return
        await save_property_owner(pid, row)
        if kind == "revenue":
            body = (
                f"{_fmt_prop(prop, row)} now has a **{up_name}**!\n"
                f"Revenue: **{property_daily_revenue(pid, row, current=True):,} 🪙/day** (+{up_boost}%) • "
                f"Value: **{property_value(pid, row):,} 🪙**"
            )
        else:
            body = (
                f"{_fmt_prop(prop, row)} now has security: thefts on it succeed 25% less often.\n"
                f"Value: **{property_value(pid, row):,} 🪙**"
            )
        await ctx.send(embed=emb("⭐ Upgrade Built", body, C_GREEN))
        # The upgrade cost folds into portfolio value — offer the records.
        await self._offer_records(ctx)

    async def _buy_gamble(self, ctx: commands.Context, prop: dict, row: dict):
        """The marketing campaign (the gamble): pay, then roll the revenue
        change, replacing any earlier roll. Its cost doesn't fold into the
        value, so there are no records to offer."""
        uid = ctx.author.id
        pid = prop["id"]
        best = emb("👑 Best Roll", f"{_fmt_prop(prop, row)}'s campaign already hit **{_pct(GAMBLE_MAX_PCT)}**, "
                                  "the best there is, so it can't be re-run.", C_PURPLE)
        if not can_buy_upgrade(row, "gamble"):
            await ctx.send(embed=best)
            return
        prior = row.get("gamble_pct")
        full_cost = gamble_cost(pid)
        cost = property_upgrade_cost(uid, full_cost)
        source = _upgrade_discount_source(uid)
        discount_note = (f"\n{source[0].upper()}{source[1:]} cut the price from "
                         f"{full_cost:,} 🪙 to {cost:,} 🪙." if cost != full_cost else "")
        if not await confirm_purchase(
            ctx, title=f"⚠️ 🎲 {GAMBLE_NAME}: RISKY",
            description=(f"Launch a {GAMBLE_NAME.lower()} for {_fmt_prop(prop, row)} and roll the dice on its "
                         f"revenue.\n{gamble_warning(pid, row)}{discount_note}"),
            cost=cost, payer=ctx.author, color=C_RED, confirm_style=discord.ButtonStyle.danger,
        ):
            return
        # The confirm wait is a long await: re-check ownership, the roll and
        # the gambling switch, then claim the roll before the charge.
        if row.get("owner_id") != uid or state.property_owners.get(pid) is not row:
            await ctx.send(embed=emb("❌ Not Yours", f"You no longer own {_fmt_prop(prop)}. You were not charged.", C_RED))
            return
        if row.get("gamble_pct") != prior:
            await ctx.send(embed=emb("🎲 Roll Changed", f"{_fmt_prop(prop, row)}'s campaign was re-run while you were "
                                                       "confirming. You were not charged.", C_PURPLE))
            return
        if not gambling_here(ctx.guild):
            await ctx.send(embed=emb(f"🎲 {GAMBLE_NAME}", "Gambling was switched off here. You were not charged.", C_GOLD))
            return
        if property_upgrade_cost(uid, full_cost) != cost:
            await ctx.send(embed=price_changed(f"The {GAMBLE_NAME.lower()}", property_upgrade_cost(uid, full_cost)))
            return
        before = property_daily_revenue(pid, row, current=True)
        row["gamble_pct"] = roll_gamble()
        if not await shop_charge(ctx, uid, cost):
            row["gamble_pct"] = prior
            return
        await save_property_owner(pid, row)
        pct = row["gamble_pct"]
        after = property_daily_revenue(pid, row, current=True)
        emoji, _, headline = gamble_outcome(pct)
        color = C_GREEN if pct > 0 else C_RED if pct < 0 else C_GOLD
        await ctx.send(embed=emb(f'{emoji} "{headline}"', (
            f"{_fmt_prop(prop, row)}'s {GAMBLE_NAME.lower()} rolled **{_pct(pct)}** of base revenue.\n"
            f"Revenue: **{after:,} 🪙/day** (was {before:,})."
            + ("\nThat's the best roll, so it's locked in." if pct == GAMBLE_MAX_PCT else "")
        ), color))

    # ── !assets rename ────────────────────────────────────────────────────
    @cmd_assets.command(name="rename",
                        help="Rename a business you own", usage="<name> <new name>")
    async def assets_rename(self, ctx: commands.Context, *args):
        if len(args) < 2:
            await ctx.send(embed=emb(
                "✏️ Rename a Business",
                "Usage: `!assets rename <property name> <new name>` — e.g. "
                "`!assets rename Tattoo Parlor Inkwell Studio`.",
                C_PURPLE,
            ))
            return
        uid = ctx.author.id
        # Greedy prefix match: the longest leading token span that resolves
        # to a property the caller owns; the rest is the new name. Longest
        # first so a new name that echoes the old one can't split too early.
        prop = row = None
        new_name = ""
        for split in range(len(args) - 1, 0, -1):
            cand = find_property(" ".join(args[:split]))
            if cand is None:
                continue
            cand_row = _owner_row(cand["id"])
            if cand_row is not None and cand_row["owner_id"] == uid:
                prop, row = cand, cand_row
                new_name = " ".join(args[split:]).strip()
                break
        if prop is None:
            await ctx.send(embed=emb(
                "❌ Unknown Property",
                "Couldn't match a property you own at the start of that — "
                "usage: `!assets rename <property name> <new name>`.",
                C_RED,
            ))
            return
        if not 1 <= len(new_name) <= 48:
            await ctx.send(embed=emb("❌ Invalid Name", "The new name must be 1–48 characters.", C_RED))
            return
        # Keep names resolvable: a custom name may not collide with a catalog
        # name/id or another business's custom name (case-insensitive).
        t = new_name.lower()
        taken = {p["name"].lower() for p in PROPERTIES} | {p["id"].replace("_", " ") for p in PROPERTIES}
        # "<catalog name> #n" is reserved for a numbered copy, released or not.
        t_base, hash_, n = t.rpartition(" #")
        if hash_ and n.isdigit():
            t = t_base if t_base in taken else t
        for other_pid, other_row in state.property_owners.items():
            if other_pid != prop["id"] and other_row.get("custom_name"):
                taken.add(other_row["custom_name"].lower())
        if t in taken:
            await ctx.send(embed=emb("❌ Name Taken", f"`{new_name}` already names another business or property.", C_RED))
            return
        prior = row.get("custom_name")
        row["custom_name"] = new_name
        try:
            await save_property_owner(prop["id"], row)
        except Exception:
            row["custom_name"] = prior
            raise
        await ctx.send(embed=emb(
            "✏️ Business Renamed",
            f"{prop['emoji']} **{prior or prop['name']}** is now {_fmt_prop(prop, row)}.",
            C_GREEN,
        ))

    # ── !assets repair ────────────────────────────────────────────────────
    # A theft leaves a deed damaged (src/property_theft.py) until this runs.
    # The insurer pays the share locked in at the theft, the owner the rest.
    # Every pick is re-checked after the confirm, then claimed (damage
    # cleared) with no await before the charge, which rolls back on failure,
    # so the button and the typed command can't both charge.
    def _repair_line(self, pid: str, row: dict) -> str:
        covered, share = property_theft.repair_split(row)
        cover = f" (insurance pays {covered:,} 🪙)" if covered else ""
        return (f"{_fmt_prop(PROPERTIES_BY_ID[pid], row)} — **{share:,} 🪙**{cover}, "
                f"restores +{property_theft.income_lost(pid, row):,} 🪙/day")

    @cmd_assets.command(name="repair", aliases=["fix"],
                        help="Repair a property damaged by theft, or all of them",
                        usage="[property name|all]")
    async def assets_repair(self, ctx: commands.Context, *, name: str = None):
        uid = ctx.author.id
        damaged = property_theft.damaged_deeds(uid)
        if not damaged:
            await ctx.send(embed=emb("🔧 Nothing to Repair", "None of your properties are damaged.", C_PURPLE))
            return
        repair_all = False
        if name is None and len(damaged) > 1:
            total = sum(property_theft.repair_split(state.property_owners[p])[1] for p in damaged)
            options = [(f"🔧 Repair all — {total:,} coins", "all")] + [
                (f"{PROPERTIES_BY_ID[p]['emoji']} {state.property_owners[p].get('custom_name') or PROPERTIES_BY_ID[p]['name']}"
                 f" — {property_theft.repair_split(state.property_owners[p])[1]:,} coins", p)
                for p in damaged[:24]
            ]
            picked = await pick_from_list(
                ctx, title="🔧 Repair Properties",
                description="\n".join(self._repair_line(p, state.property_owners[p]) for p in damaged),
                options=options, placeholder="Pick a property, or repair all…", multi=False,
            )
            if not picked:
                return
            repair_all = picked[0] == "all"
            pids = damaged if repair_all else [picked[0]]
        elif name is None:
            pids = damaged
        elif name.strip().lower() == "all":
            repair_all = True
            pids = damaged
        else:
            prop = find_property(name)
            if prop is None:
                await ctx.send(embed=emb("❌ Unknown Property", f"No property called `{name}` — see `!assets`.", C_RED))
                return
            row = _owner_row(prop["id"])
            if row is None or row["owner_id"] != uid:
                await ctx.send(embed=emb("❌ Not Yours", f"You don't own {_fmt_prop(prop)}.", C_RED))
                return
            if not property_theft.is_damaged(row):
                await ctx.send(embed=emb("🔧 Not Damaged", f"{_fmt_prop(prop, row)} doesn't need repairs.", C_PURPLE))
                return
            pids = [prop["id"]]

        total = sum(property_theft.repair_split(state.property_owners[p])[1] for p in pids)
        lines = [self._repair_line(p, state.property_owners[p]) for p in pids]
        if repair_all and not savings_needed(uid, total, ctx.guild):
            lines.append("\nIf your wallet runs short, the deeds losing the most income are repaired first.")
        if not await confirm_purchase(
            ctx, title="🔧 Repair", description="\n".join(lines), cost=total, payer=ctx.author,
        ):
            return

        # Re-check after the long confirm and claim with no await before the
        # charge. A repair-all spends what there is in damaged_deeds' order.
        budget = spendable(uid)
        chosen, short = [], []
        spend = 0
        for pid in property_theft.damaged_deeds(uid):
            if pid not in pids:
                continue
            share = property_theft.repair_split(state.property_owners[pid])[1]
            if repair_all and uid not in state.godmode_users and spend + share > budget:
                short.append(pid)
                continue
            chosen.append(pid)
            spend += share
        if not chosen:
            if short:
                await ctx.send(embed=emb(
                    "💸 Insufficient Funds",
                    f"Your wallet doesn't cover any of those repairs. Balance: {await get_balance(uid):,} 🪙", C_RED))
            else:
                await ctx.send(embed=emb("🔧 Nothing to Repair", "Those properties were already repaired. You were not charged.", C_PURPLE))
            return
        priors = {pid: property_theft.clear_damage(state.property_owners[pid]) for pid in chosen}
        rows = {pid: {**state.property_owners[pid], **priors[pid]} for pid in chosen}
        if not await shop_charge(ctx, uid, spend):
            for pid, prior in priors.items():
                property_theft.restore(state.property_owners[pid], prior)
            return
        for pid in chosen:
            await save_property_owner(pid, state.property_owners[pid])
        body = [self._repair_line(pid, rows[pid]).replace(", restores", ", restored") for pid in chosen]
        body.append(f"\nYou paid **{spend:,} 🪙**.")
        if short:
            body.append("Not enough left for: " + ", ".join(
                _fmt_prop(PROPERTIES_BY_ID[p], state.property_owners[p]) for p in short) + ".")
        await ctx.send(embed=emb("🔧 Repaired", "\n".join(body), C_GREEN))

    # ── !assets autorepair ────────────────────────────────────────────────
    # src/property_repair.py does the repairing: at the theft, then at each
    # daily claim while the wallet falls short. Switching it on also tries
    # the deeds already damaged.
    @cmd_assets.command(name="autorepair", aliases=["auto-repair"],
                        help="Repair robbed properties automatically from your wallet",
                        usage="[on|off]")
    async def assets_autorepair(self, ctx: commands.Context, setting: str = None):
        uid = ctx.author.id
        await _ensure_user(uid)
        user = state.economy["users"][str(uid)]
        current = bool(user.get("auto_repair"))
        word = (setting or "").lower()
        if word in ("on", "off"):
            enabled = word == "on"
        elif setting is None:
            enabled = await confirm_choice(
                ctx, title="🔧 Auto-Repair",
                description=(f"Auto-repair is **{'on' if current else 'off'}**. When it's on, a robbed property "
                             "is repaired from your wallet as soon as it covers your share of the bill, or at "
                             "your next daily claim if it doesn't yet. Savings are never touched."),
                choices=[{"label": "On", "value": True, "default": current},
                         {"label": "Off", "value": False, "default": not current}],
                payer=ctx.author,
            )
            if enabled is None:
                return
        else:
            await ctx.send(embed=emb("🔧 Auto-Repair", "Use `!assets autorepair on` or `off`.", C_RED))
            return
        user["auto_repair"] = enabled
        await save_economy(uid=uid)
        if not enabled:
            await ctx.send(embed=emb("🔧 Auto-Repair Off", "Robbed properties wait for `!assets repair`.", C_GREEN))
            return
        body = ["Robbed properties are repaired from your wallet as soon as it covers your share."]
        fixed, spent = await auto_repair(uid)
        if fixed:
            body.append("Repaired now: " + ", ".join(
                _fmt_prop(PROPERTIES_BY_ID[p], state.property_owners[p]) for p in fixed) + f" for **{spent:,} 🪙**.")
        if property_theft.damaged_deeds(uid):
            body.append("Your wallet doesn't cover the rest yet; they're tried again at your next daily claim.")
        await ctx.send(embed=emb("🔧 Auto-Repair On", "\n".join(body), C_GREEN))


async def setup(bot):
    await bot.add_cog(AssetsCog(bot))
