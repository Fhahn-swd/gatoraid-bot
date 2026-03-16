from __future__ import annotations

import asyncio
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, Tuple

import discord
from discord.ext import commands
from discord import app_commands

from config import (
    DISCORD_TOKEN,
    GSHEET_REGISTRY_SPREADSHEET_ID,
    ADMIN_APPROVER_USER_ID,
    GOOGLE_OAUTH_TOKEN_JSON,   # <-- NEW (OAuth token path)
)

from sheets import SheetsLogger


# ----------------------------
# Discord setup
# ----------------------------
INTENTS = discord.Intents.default()
INTENTS.message_content = True  # required for prefix !run and reading prompt replies

bot = commands.Bot(command_prefix="!", intents=INTENTS, help_command=None)

# OAuth-based SheetsLogger (creates spreadsheets under YOUR Google account)
sheets_logger = SheetsLogger(
    oauth_token_path=GOOGLE_OAUTH_TOKEN_JSON,
    registry_spreadsheet_id=GSHEET_REGISTRY_SPREADSHEET_ID,
)


# ----------------------------
# Approval system (unique token)
# ----------------------------
APPROVAL_TOKEN_TTL_SECONDS = 24 * 60 * 60  # 24 hours
MAX_RUNS_PER_WEEK = 2
MAX_RUNS_PER_COMMAND = 2
EST = timezone(timedelta(hours=-5))


@dataclass
class PendingApproval:
    token: str
    user_id: int
    user_name: str
    guild_id: int
    guild_name: str
    created_ts: float
    expires_ts: float


@dataclass
class RunAggregate:
    run_id: str
    owner_user_id: int
    guild_id: int
    guild_name: str
    channel_name: str
    entered_guild_name: str
    run_type: str
    difficulty: str
    run_start_est: datetime
    total_gold: int
    entries: int
    last_update_est: datetime
    status: str


PENDING_BY_TOKEN: dict[str, PendingApproval] = {}
PENDING_BY_USER: dict[int, str] = {}
ACTIVE_RUN_USERS: set[int] = set()
SHEETS_WRITE_LOCK = asyncio.Lock()
RUN_STATE_LOCK = asyncio.Lock()
CURRENT_RUN_BY_SCOPE: dict[Tuple[int, str], str] = {}
RUNS_BY_ID: dict[str, RunAggregate] = {}
RUN_SEQUENCE = 0


def _now() -> float:
    return time.time()


def _make_token() -> str:
    return secrets.token_urlsafe(16)


def _pop_pending(token: str) -> Optional[PendingApproval]:
    pending = PENDING_BY_TOKEN.get(token)
    if not pending:
        return None

    if _now() > pending.expires_ts:
        PENDING_BY_TOKEN.pop(token, None)
        PENDING_BY_USER.pop(pending.user_id, None)
        return None

    PENDING_BY_TOKEN.pop(token, None)
    PENDING_BY_USER.pop(pending.user_id, None)
    return pending


async def _send_admin_approval_dm(pending: PendingApproval) -> None:
    admin_user = await bot.fetch_user(ADMIN_APPROVER_USER_ID)
    await admin_user.send(
        "**Approval requested for RaidCuts bot**\n"
        f"- User: `{pending.user_name}`\n"
        f"- User ID: `{pending.user_id}`\n"
        f"- Guild: `{pending.guild_name}` (`{pending.guild_id}`)\n"
        f"- Token expires: <t:{int(pending.expires_ts)}:R>\n\n"
        "Approve / deny with these unique commands:\n"
        f"- `/raidcuts approve token:{pending.token}`\n"
        f"- `/raidcuts deny token:{pending.token}`"
    )


async def ensure_user_approved(ctx: commands.Context) -> bool:
    """
    True  => user is registered, proceed
    False => user not registered; request approval and ask user to retry later
    """
    if ctx.guild is None:
        await ctx.send("This command must be used in a server (guild), not DMs.")
        return False

    user_id = ctx.author.id

    if sheets_logger.is_user_registered(user_id):
        return True

    if user_id in PENDING_BY_USER:
        await ctx.send("â³ Your access request is pending admin approval. Try `!run` again after approval.")
        return False

    token = _make_token()
    pending = PendingApproval(
        token=token,
        user_id=user_id,
        user_name=str(ctx.author),
        guild_id=ctx.guild.id,
        guild_name=ctx.guild.name,
        created_ts=_now(),
        expires_ts=_now() + APPROVAL_TOKEN_TTL_SECONDS,
    )

    PENDING_BY_TOKEN[token] = pending
    PENDING_BY_USER[user_id] = token

    try:
        await _send_admin_approval_dm(pending)
        await ctx.send(
            "ðŸ”’ Youâ€™re not registered yet. Iâ€™ve requested admin approval. "
            "Please try `!run` again after youâ€™re approved."
        )
    except discord.Forbidden:
        await ctx.send(
            "ðŸ”’ Youâ€™re not registered yet, but I couldn't DM the admin (DMs disabled). "
            "Ask the admin to enable DMs or contact them directly."
        )

    return False

# ----------------------------
# Error Handler
# ----------------------------
@bot.event
async def on_command_error(ctx: commands.Context, error: Exception):
    # Unwrap discord.py's wrapper
    original = getattr(error, "original", error)

    if isinstance(error, commands.CommandNotFound):
        # Ignore unknown commands so typos do not spam traceback logs.
        return

    if isinstance(original, discord.Forbidden):
        perms = ctx.channel.permissions_for(ctx.guild.me) if ctx.guild and ctx.guild.me else None
        await ctx.send(
            "âŒ Iâ€™m missing permissions in this channel.\n"
            f"- Channel: {ctx.channel.mention}\n"
            f"- Required: View Channel, Send Messages, Read Message History\n"
            f"- My perms here: {perms}\n"
            "Ask an admin to fix channel overrides or re-invite me with proper permissions."
        )
        return

    # Fall back to default
    raise error

# ----------------------------
# Admin slash commands: /raidcuts approve|deny token:...
# ----------------------------
class RaidCutsAdmin(app_commands.Group):
    def __init__(self):
        super().__init__(name="raidcuts", description="Admin controls for RaidCuts bot")

    @app_commands.command(name="approve", description="Approve a pending user using an approval token")
    @app_commands.describe(token="Approval token from the bot DM")
    async def approve(self, interaction: discord.Interaction, token: str):
        if interaction.user.id != ADMIN_APPROVER_USER_ID:
            await interaction.response.send_message("Not authorized.", ephemeral=True)
            return

        pending = _pop_pending(token)
        if not pending:
            await interaction.response.send_message("Invalid or expired token.", ephemeral=True)
            return

        ss = sheets_logger.get_or_create_user_spreadsheet(
            user_id=pending.user_id,
            user_name=pending.user_name,
        )

        await interaction.response.send_message(
            f"âœ… Approved `{pending.user_name}` ({pending.user_id}).\nSpreadsheet: {ss.url}",
            ephemeral=True,
        )

        try:
            u = await bot.fetch_user(pending.user_id)
            await u.send(
                "You have been approved. You can now run `!run` in the server.\n"
                f"Your spreadsheet: {ss.url}"
            )
        except Exception:
            pass

    @app_commands.command(name="deny", description="Deny a pending user using an approval token")
    @app_commands.describe(token="Approval token from the bot DM")
    async def deny(self, interaction: discord.Interaction, token: str):
        if interaction.user.id != ADMIN_APPROVER_USER_ID:
            await interaction.response.send_message("Not authorized.", ephemeral=True)
            return

        pending = _pop_pending(token)
        if not pending:
            await interaction.response.send_message("Invalid or expired token.", ephemeral=True)
            return

        await interaction.response.send_message(
            f"âŒ Denied `{pending.user_name}` ({pending.user_id}).",
            ephemeral=True,
        )

        try:
            u = await bot.fetch_user(pending.user_id)
            await u.send("âŒ Your request to use the logging bot was denied.")
        except Exception:
            pass


bot.tree.add_command(RaidCutsAdmin())


# -------------------------
# Backend: compute "cuts"
# -------------------------
def compute_cuts(gold: int, difficulty: str, new_run: bool) -> Dict[str, Any]:
    """
    Policy:
      - Community: 1% for all difficulties
      - Guild cut: 75% for normal/heroic, 80% for mythic
      - AD cut:    24% for normal/heroic, 19% for mythic
    """
    diff = difficulty.lower()
    if diff in {"normal", "heroic"}:
        cut_guild_cut_pct = 0.75
        cut_ad_cut_pct = 0.24
    elif diff == "mythic":
        cut_guild_cut_pct = 0.80
        cut_ad_cut_pct = 0.19
    else:
        raise ValueError("difficulty must be normal, heroic, or mythic")

    cut_community = round(gold * 0.01)
    cut_guild_cut = round(gold * cut_guild_cut_pct)
    cut_ad_cut = gold - cut_community - cut_guild_cut

    return {
        "cut_community": cut_community,
        "cut_guild_cut": cut_guild_cut,
        "cut_ad_cut": cut_ad_cut,
        "notes": "new_run" if new_run else "existing_run",
    }


# -------------------------
# Prompt helpers
# -------------------------
async def ask(
    ctx: commands.Context,
    question: str,
    *,
    timeout: int = 90,
    max_invalid: int = 2,
    allowed: Optional[set[str]] = None,
    transform=lambda s: s,
    validator=lambda s: True,
) -> str:
    await ctx.send(question)

    def check(m: discord.Message) -> bool:
        return m.author.id == ctx.author.id and m.channel.id == ctx.channel.id

    invalid_count = 0
    while True:
        try:
            msg: discord.Message = await bot.wait_for("message", check=check, timeout=timeout)
        except asyncio.TimeoutError:
            raise RuntimeError("Timed out waiting for a response.")

        content = msg.content.strip()

        if content.lower() in {"!cancel", "cancel", "stop"}:
            raise RuntimeError("Run cancelled.")

        if allowed is not None and content.lower() not in allowed:
            invalid_count += 1
            if invalid_count > max_invalid:
                raise RuntimeError("Too many invalid responses. Run cancelled.")
            remaining = max_invalid - invalid_count + 1
            await ctx.send(
                f"Invalid response. Allowed: {', '.join(sorted(allowed))}. "
                f"Attempts left: {remaining}"
            )
            continue

        if not validator(content):
            invalid_count += 1
            if invalid_count > max_invalid:
                raise RuntimeError("Too many invalid responses. Run cancelled.")
            remaining = max_invalid - invalid_count + 1
            await ctx.send(f"Invalid response format. Attempts left: {remaining}")
            continue

        try:
            return transform(content)
        except Exception:
            invalid_count += 1
            if invalid_count > max_invalid:
                raise RuntimeError("Too many invalid responses. Run cancelled.")
            remaining = max_invalid - invalid_count + 1
            await ctx.send(f"Could not parse that value. Attempts left: {remaining}")


def parse_yes_no(s: str) -> bool:
    return s.strip().lower() in {"y", "yes", "true", "1"}


def is_int(s: str) -> bool:
    try:
        int(s.replace(",", "").strip())
        return True
    except ValueError:
        return False


def parse_gold_input(value: str) -> int:
    text = value.strip().lower().replace(",", "")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([km]?)", text)
    if not match:
        raise ValueError("Invalid gold input format.")

    amount = float(match.group(1))
    suffix = match.group(2)
    if suffix == "k":
        amount *= 1_000
    elif suffix == "m":
        amount *= 1_000_000

    return int(round(amount))


def is_valid_gold_input(value: str) -> bool:
    try:
        parse_gold_input(value)
        return True
    except ValueError:
        return False


def parse_run_id_from_notes(notes: str) -> Optional[str]:
    match = re.search(r"run_id:([A-Za-z0-9\-]+)", notes or "")
    return match.group(1) if match else None


def parse_run_type_from_notes(notes: str) -> Optional[str]:
    match = re.search(r"run_type:([A-Za-z0-9_\-]+)", notes or "")
    return match.group(1) if match else None


def is_modern_run_id(run_id: str) -> bool:
    return bool(re.match(r"^RUN-\d{8}-\d{6}-\d{6}-[A-F0-9]{4}$", run_id or ""))


def col_to_a1(col_num: int) -> str:
    result = ""
    n = col_num
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result = chr(65 + rem) + result
    return result


def get_runs_from_worksheet(ws) -> dict[str, dict[str, Any]]:
    rows = ws.get_all_values()
    if len(rows) <= 1:
        return {}

    header = rows[0]
    required = ["run_start_est", "difficulty", "gold", "notes", "run_status"]
    if any(col not in header for col in required):
        return {}

    idx = {name: header.index(name) for name in required}
    idx_run_id = header.index("run_id") if "run_id" in header else None

    runs: dict[str, dict[str, Any]] = {}
    for row in rows[1:]:
        run_id = ""
        if idx_run_id is not None and len(row) > idx_run_id:
            run_id = (row[idx_run_id] or "").strip()
        if not run_id and len(row) > idx["notes"]:
            run_id = parse_run_id_from_notes(row[idx["notes"]]) or ""
        if not run_id:
            continue

        run_start_est = row[idx["run_start_est"]] if len(row) > idx["run_start_est"] else ""
        difficulty = (row[idx["difficulty"]] if len(row) > idx["difficulty"] else "normal").lower()
        run_status = (row[idx["run_status"]] if len(row) > idx["run_status"] else "active").lower()
        run_type = parse_run_type_from_notes(row[idx["notes"]] if len(row) > idx["notes"] else "") or ""

        gold = 0
        if len(row) > idx["gold"]:
            try:
                gold = int((row[idx["gold"]] or "0").replace(",", "").strip())
            except ValueError:
                gold = 0

        agg = runs.setdefault(
            run_id,
            {
                "run_id": run_id,
                "run_start_est": run_start_est,
                "difficulty": difficulty,
                "run_status": run_status,
                "run_type": run_type,
                "total_gold": 0,
                "entries": 0,
            },
        )
        agg["total_gold"] += gold
        agg["entries"] += 1
        # Keep latest seen status/type in case older rows differ.
        agg["run_status"] = run_status or agg["run_status"]
        if run_type:
            agg["run_type"] = run_type

    return runs


def parse_run_start_est_input(value: str) -> datetime:
    text = value.strip()
    if text.lower() == "now":
        return datetime.now(EST)

    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.replace(tzinfo=EST)
        except ValueError:
            continue

    raise ValueError("Invalid datetime format.")


def _is_valid_run_start_input(value: str) -> bool:
    try:
        parse_run_start_est_input(value)
        return True
    except ValueError:
        return False


async def has_active_run_for_scope(guild_id: int, entered_guild_name: str) -> bool:
    scope_key = _build_scope_key(guild_id, entered_guild_name)
    async with RUN_STATE_LOCK:
        run_id = CURRENT_RUN_BY_SCOPE.get(scope_key)
        if not run_id:
            return False
        agg = RUNS_BY_ID.get(run_id)
        return bool(agg and agg.status == "active")


def _normalize_entered_guild_name(name: str) -> str:
    return name.strip().lower()


def _build_scope_key(guild_id: int, entered_guild_name: str) -> Tuple[int, str]:
    return guild_id, _normalize_entered_guild_name(entered_guild_name)


def _next_run_id(now_est: datetime) -> str:
    global RUN_SEQUENCE
    RUN_SEQUENCE += 1
    # Collision-safe across restarts/processes while preserving readable ordering.
    # Example: RUN-20260311-224512-000001-A1B2
    return f"RUN-{now_est.strftime('%Y%m%d-%H%M%S')}-{RUN_SEQUENCE:06d}-{secrets.token_hex(2).upper()}"


async def assign_and_track_run(
    *,
    owner_user_id: int,
    guild_id: int,
    guild_name: str,
    channel_name: str,
    entered_guild_name: str,
    run_type: str,
    difficulty: str,
    new_run: bool,
    gold: int,
    now_est: datetime,
    run_start_est_override: Optional[datetime] = None,
    selected_run_id: Optional[str] = None,
    selected_run_status: Optional[str] = None,
) -> Tuple[RunAggregate, bool]:
    scope_key = _build_scope_key(guild_id, entered_guild_name)

    async with RUN_STATE_LOCK:
        if selected_run_id:
            agg = RUNS_BY_ID.get(selected_run_id)
            if not agg:
                agg = RunAggregate(
                    run_id=selected_run_id,
                    owner_user_id=owner_user_id,
                    guild_id=guild_id,
                    guild_name=guild_name,
                    channel_name=channel_name,
                    entered_guild_name=entered_guild_name,
                    run_type=run_type,
                    difficulty=difficulty,
                    run_start_est=run_start_est_override or now_est,
                    total_gold=0,
                    entries=0,
                    last_update_est=now_est,
                    status=selected_run_status or "active",
                )
                RUNS_BY_ID[selected_run_id] = agg

            agg.total_gold += gold
            agg.entries += 1
            agg.last_update_est = now_est
            if selected_run_status:
                agg.status = selected_run_status
            if agg.status == "active":
                CURRENT_RUN_BY_SCOPE[scope_key] = agg.run_id
            return agg, False

        existing_run_id = CURRENT_RUN_BY_SCOPE.get(scope_key)

        if new_run or not existing_run_id:
            run_id = _next_run_id(now_est)
            agg = RunAggregate(
                run_id=run_id,
                owner_user_id=owner_user_id,
                guild_id=guild_id,
                guild_name=guild_name,
                channel_name=channel_name,
                entered_guild_name=entered_guild_name,
                run_type=run_type,
                difficulty=difficulty,
                run_start_est=run_start_est_override or now_est,
                total_gold=gold,
                entries=1,
                last_update_est=now_est,
                status="active",
            )
            RUNS_BY_ID[run_id] = agg
            CURRENT_RUN_BY_SCOPE[scope_key] = run_id
            return agg, True

        agg = RUNS_BY_ID[existing_run_id]
        if agg.status != "active":
            run_id = _next_run_id(now_est)
            agg = RunAggregate(
                run_id=run_id,
                owner_user_id=owner_user_id,
                guild_id=guild_id,
                guild_name=guild_name,
                channel_name=channel_name,
                entered_guild_name=entered_guild_name,
                run_type=run_type,
                difficulty=difficulty,
                run_start_est=run_start_est_override or now_est,
                total_gold=gold,
                entries=1,
                last_update_est=now_est,
                status="active",
            )
            RUNS_BY_ID[run_id] = agg
            CURRENT_RUN_BY_SCOPE[scope_key] = run_id
            return agg, True

        agg.total_gold += gold
        agg.entries += 1
        agg.last_update_est = now_est
        return agg, False


def _parse_est_timestamp(value: str) -> Optional[datetime]:
    value = (value or "").strip()
    if not value:
        return None

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(EST)
    except ValueError:
        return None


def count_runs_this_week(ws, now_est: datetime) -> int:
    all_rows = ws.get_all_values()
    if len(all_rows) <= 1:
        return 0

    week = now_est.isocalendar()
    count = 0
    for row in all_rows[1:]:
        if not row:
            continue
        ts = _parse_est_timestamp(row[0] if len(row) > 0 else "")
        if not ts:
            continue

        row_week = ts.isocalendar()
        if row_week.year == week.year and row_week.week == week.week:
            count += 1
    return count


def summary_embed(
    *,
    invoker: discord.Member,
    guild_name: str,
    channel_name: str,
    run_type: str,
    new_run: bool,
    difficulty: str,
    entered_guild_name: str,
    gold: int,
    cuts: Dict[str, Any],
    weekly_count: int,
    run_id: str,
    run_start_est: datetime,
    run_total_gold: int,
    run_status: str,
) -> discord.Embed:
    color_by_difficulty = {
        "normal": discord.Color.light_grey(),
        "heroic": discord.Color.gold(),
        "mythic": discord.Color.red(),
    }
    color = color_by_difficulty.get(difficulty, discord.Color.blurple())

    embed = discord.Embed(
        title="Run Logged",
        color=color,
        timestamp=datetime.now(EST),
    )
    embed.add_field(name="Category", value=f"`{run_type}` / `{difficulty}`", inline=True)
    embed.add_field(name="Run State", value="`new`" if new_run else "`existing`", inline=True)
    embed.add_field(name="Source", value=f"`{guild_name}` / `#{channel_name}`", inline=False)
    embed.add_field(name="Entered Guild", value=f"`{entered_guild_name}`", inline=True)
    embed.add_field(name="Run ID", value=f"`{run_id}`", inline=True)
    embed.add_field(name="Run Start (EST)", value=f"`{run_start_est.strftime('%Y-%m-%d %H:%M:%S')}`", inline=True)
    embed.add_field(name="Run Status", value=f"`{run_status}`", inline=True)
    embed.add_field(name="Invoker", value=invoker.mention, inline=True)
    embed.add_field(name="Gold", value=f"`{gold}`", inline=True)
    embed.add_field(name="Run Total Gold", value=f"`{run_total_gold}`", inline=True)
    embed.add_field(name="Community (1%)", value=f"`{cuts['cut_community']}`", inline=True)
    embed.add_field(name="Guild Cut", value=f"`{cuts['cut_guild_cut']}`", inline=True)
    embed.add_field(name="AD Cut", value=f"`{cuts['cut_ad_cut']}`", inline=True)
    embed.set_footer(text=f"Runs logged this week (EST): {weekly_count}/{MAX_RUNS_PER_WEEK}")
    return embed


# -------------------------
# Command: !run
# -------------------------
@bot.command(name="run")
async def run_command(ctx: commands.Context):
    if ctx.guild is None:
        await ctx.send("This command must be used in a server (guild), not DMs.")
        return

    approved = await ensure_user_approved(ctx)
    if not approved:
        return

    invoker = ctx.author
    if invoker.id in ACTIVE_RUN_USERS:
        await ctx.send("You already have an active `!run` session in progress.")
        return

    ACTIVE_RUN_USERS.add(invoker.id)

    guild = ctx.guild
    channel_name = getattr(ctx.channel, "name", "unknown")

    print(f"[RUN] Invoked by {invoker} ({invoker.id}) in {guild.name} ({guild.id}) #{channel_name}")

    try:
        await ctx.send(
            "**Run Form**\n"
            "1. Run type: `inhouse` or `guild`\n"
            "2. Is this a new run? `yes/no`\n"
            "3. If new: choose difficulty; if existing: select run ID\n"
            "4. Entered guild name (auto=`inhouse` for inhouse runs)\n"
            "5. Run start time (EST) for new runs\n"
            "6. Gold collected\n\n"
            "Type `!cancel` any time to abort."
        )

        user_ss = sheets_logger.get_or_create_user_spreadsheet(
            user_id=invoker.id,
            user_name=str(invoker),
        )

        logs_written = 0
        while logs_written < MAX_RUNS_PER_COMMAND:
            run_type = await ask(
                ctx,
                "**Run type?** (`inhouse` / `guild`)",
                allowed={"inhouse", "guild"},
                transform=lambda s: s.lower(),
            )

            new_run_str = await ask(
                ctx,
                "**Is this a new run?** (yes/no)",
                allowed={"yes", "no", "y", "n"},
            )
            new_run = parse_yes_no(new_run_str)

            if run_type == "inhouse":
                entered_guild_name = "inhouse"
                await ctx.send("Entered guild set to `inhouse` for inhouse runs.")
            else:
                entered_guild_name = await ask(
                    ctx,
                    "**Name of the guild?** (free text)",
                    validator=lambda s: 1 <= len(s.strip()) <= 80,
                )

            selected_run_id: Optional[str] = None
            selected_run_status: Optional[str] = None
            run_start_est_override: Optional[datetime] = None
            if new_run:
                difficulty = await ask(
                    ctx,
                    "**Difficulty?** (`normal` / `heroic` / `mythic`)",
                    allowed={"normal", "heroic", "mythic"},
                    transform=lambda s: s.lower(),
                )
                run_start_input = await ask(
                    ctx,
                    "**Run start (EST)?** (`YYYY-MM-DD HH:MM` or `now`)",
                    validator=lambda s: s.strip().lower() == "now" or _is_valid_run_start_input(s),
                )
                run_start_est_override = parse_run_start_est_input(run_start_input)
            else:
                ws_existing = sheets_logger.get_entered_guild_tab_if_exists(user_ss, entered_guild_name)
                if ws_existing is None:
                    await ctx.send(
                        f"No runs found for `{entered_guild_name}`. "
                        "Use `new run = yes` to create one."
                    )
                    continue

                runs = get_runs_from_worksheet(ws_existing)
                available_runs = {
                    rid: data for rid, data in runs.items()
                    if (data.get("run_status") or "active").lower() == "active"
                }
                if not available_runs:
                    await ctx.send(
                        f"No active runs available for `{entered_guild_name}`. "
                        "Use `!run_status <RUN-ID> active` or create a new run."
                    )
                    continue

                run_lines = []
                for rid, data in sorted(available_runs.items(), key=lambda item: item[1].get("run_start_est", ""), reverse=True):
                    run_lines.append(
                        f"- `{rid}` | start `{data.get('run_start_est', '')}` | "
                        f"difficulty `{data.get('difficulty', 'normal')}` | total `{data.get('total_gold', 0)}`"
                    )
                await ctx.send("**Available active runs**\n" + "\n".join(run_lines[:15]))

                selected_run_input = await ask(
                    ctx,
                    "**Which run ID do you want to update?**",
                    validator=lambda s: s.strip() in available_runs,
                )
                selected_run_id = selected_run_input.strip()
                selected = available_runs[selected_run_id]
                difficulty = (selected.get("difficulty") or "normal").lower()
                selected_run_status = (selected.get("run_status") or "active").lower()
                run_start_est_override = _parse_est_timestamp(selected.get("run_start_est", ""))
                await ctx.send(
                    f"Selected `{selected_run_id}` "
                    f"(difficulty `{difficulty}`, start `{selected.get('run_start_est', '')}`)."
                )

            gold_str = await ask(
                ctx,
                "**How much gold was collected?** (`100000`, `100,000`, `100k`, `100m`)",
                validator=is_valid_gold_input,
            )
            gold = parse_gold_input(gold_str)

            cuts = compute_cuts(gold=gold, difficulty=difficulty, new_run=new_run)
            notes = cuts.get("notes", "")
            cuts["notes"] = f"{notes};run_type:{run_type}" if notes else f"run_type:{run_type}"
            now_est = datetime.now(EST)
            run_agg, run_created = await assign_and_track_run(
                owner_user_id=invoker.id,
                guild_id=guild.id,
                guild_name=guild.name,
                channel_name=channel_name,
                entered_guild_name=entered_guild_name,
                run_type=run_type,
                difficulty=difficulty,
                new_run=new_run,
                gold=gold,
                now_est=now_est,
                run_start_est_override=run_start_est_override,
                selected_run_id=selected_run_id,
                selected_run_status=selected_run_status,
            )
            timestamp_est = now_est.isoformat(timespec="seconds")
            run_start_est = run_agg.run_start_est.isoformat(timespec="seconds")

            async with SHEETS_WRITE_LOCK:
                ws = sheets_logger.get_or_create_entered_guild_tab(
                    user_spreadsheet=user_ss,
                    entered_guild_name=entered_guild_name,
                )

                weekly_count = count_runs_this_week(ws, now_est)
                row = [
                    timestamp_est,
                    run_start_est,
                    str(guild.id),
                    guild.name,
                    channel_name,
                    str(invoker.id),
                    str(invoker),
                    str(new_run),
                    difficulty,
                    entered_guild_name,
                    gold,
                    cuts["cut_community"],
                    cuts["cut_guild_cut"],
                    cuts["cut_ad_cut"],
                    cuts.get("notes", ""),
                    run_agg.status,
                    run_agg.run_id,
                ]
                sheets_logger.append_run(ws, row)

            if not new_run and run_created:
                await ctx.send(
                    f"No active run existed for `{entered_guild_name}`. "
                    f"Started new run `{run_agg.run_id}` automatically."
                )

            if weekly_count >= MAX_RUNS_PER_WEEK:
                await ctx.send(
                    f"Note: this is run `{weekly_count + 1}` this EST week for `{entered_guild_name}` "
                    f"(usual target is about {MAX_RUNS_PER_WEEK}/week). Logging anyway."
                )
            logs_written += 1

            embed = summary_embed(
                invoker=invoker,
                guild_name=guild.name,
                channel_name=channel_name,
                run_type=run_type,
                new_run=new_run,
                difficulty=difficulty,
                entered_guild_name=entered_guild_name,
                gold=gold,
                cuts=cuts,
                weekly_count=weekly_count + 1,
                run_id=run_agg.run_id,
                run_start_est=run_agg.run_start_est,
                run_total_gold=run_agg.total_gold,
                run_status=run_agg.status,
            )
            await ctx.send(embed=embed)

            if logs_written >= MAX_RUNS_PER_COMMAND:
                await ctx.send(
                    f"Reached add limit for this command ({MAX_RUNS_PER_COMMAND} runs). "
                    "Run `!run` again to log more."
                )
                break

            add_more_str = await ask(
                ctx,
                "**Add another run now?** (yes/no)",
                allowed={"yes", "no", "y", "n"},
            )
            if not parse_yes_no(add_more_str):
                break

    except Exception as e:
        await ctx.send(f"Error: {e}")
    finally:
        ACTIVE_RUN_USERS.discard(invoker.id)


@bot.command(name="run_total")
async def run_total_command(ctx: commands.Context, run_id: Optional[str] = None):
    if run_id is None:
        await ctx.send("Usage: `!run_total <RUN-ID>`")
        return

    approved = await ensure_user_approved(ctx)
    if not approved:
        return

    run_id_clean = run_id.strip()

    user_ss = sheets_logger.get_or_create_user_spreadsheet(
        user_id=ctx.author.id,
        user_name=str(ctx.author),
    )

    matches: list[dict[str, str]] = []
    weekly_count = 0
    weekly_count_ws = None
    for ws in user_ss.worksheets():
        rows = ws.get_all_values()
        if len(rows) <= 1:
            continue

        header = rows[0]
        required = [
            "run_start_est",
            "guild_name",
            "channel_name",
            "difficulty",
            "entered_guild_name",
            "gold",
            "notes",
            "run_status",
        ]
        if any(col not in header for col in required):
            continue

        idx = {name: header.index(name) for name in required}
        idx_run_id = header.index("run_id") if "run_id" in header else None
        ws_had_match = False
        for row in rows[1:]:
            if len(row) <= idx["notes"] and idx_run_id is None:
                continue
            row_run_id = ""
            if idx_run_id is not None and len(row) > idx_run_id:
                row_run_id = (row[idx_run_id] or "").strip()
            if not row_run_id and len(row) > idx["notes"]:
                row_run_id = parse_run_id_from_notes(row[idx["notes"]]) or ""
            if row_run_id != run_id_clean:
                continue
            ws_had_match = True

            matches.append(
                {
                    "run_start_est": row[idx["run_start_est"]] if len(row) > idx["run_start_est"] else "",
                    "guild_name": row[idx["guild_name"]] if len(row) > idx["guild_name"] else "",
                    "channel_name": row[idx["channel_name"]] if len(row) > idx["channel_name"] else "",
                    "difficulty": row[idx["difficulty"]] if len(row) > idx["difficulty"] else "",
                    "entered_guild_name": row[idx["entered_guild_name"]] if len(row) > idx["entered_guild_name"] else "",
                    "gold": row[idx["gold"]] if len(row) > idx["gold"] else "0",
                    "notes": row[idx["notes"]] if len(row) > idx["notes"] else "",
                    "run_status": row[idx["run_status"]] if len(row) > idx["run_status"] else "active",
                }
            )

        if ws_had_match:
            weekly_count_ws = ws

    if not matches:
        await ctx.send(f"Run ID `{run_id_clean}` not found in your spreadsheet.")
        return

    # Handle legacy run_id collisions by grouping rows into distinct run contexts.
    grouped: dict[Tuple[str, str, str, str, str, str], list[dict[str, str]]] = {}
    for m in matches:
        key = (
            m["run_start_est"],
            m["entered_guild_name"],
            m["guild_name"],
            m["channel_name"],
            m["difficulty"],
            parse_run_type_from_notes(m["notes"]) or "",
        )
        grouped.setdefault(key, []).append(m)

    if len(grouped) > 1:
        # Choose the most recent run_start_est and warn the user.
        sorted_groups = sorted(
            grouped.items(),
            key=lambda item: _parse_est_timestamp(item[0][0]) or datetime.min.replace(tzinfo=EST),
            reverse=True,
        )
        selected_key, selected_rows = sorted_groups[0]
        await ctx.send(
            f"Warning: run ID `{run_id_clean}` matched multiple historical runs. "
            "Using the most recent run_start_est group."
        )
    else:
        selected_key, selected_rows = next(iter(grouped.items()))

    if weekly_count_ws is not None:
        weekly_count = count_runs_this_week(weekly_count_ws, datetime.now(EST))

    total_gold = 0
    for m in selected_rows:
        try:
            total_gold += int((m["gold"] or "0").replace(",", "").strip())
        except ValueError:
            continue

    run_start_est_str, entered_guild_name, guild_name, channel_name, difficulty_raw, run_type_raw = selected_key
    difficulty = (difficulty_raw or "normal").lower()
    run_start_est = _parse_est_timestamp(run_start_est_str) or datetime.now(EST)
    run_status = selected_rows[0]["run_status"] or "active"
    run_type = run_type_raw or ("inhouse" if entered_guild_name.lower() == "inhouse" else "guild")
    entries = len(selected_rows)

    total_cuts = compute_cuts(
        gold=total_gold,
        difficulty=difficulty,
        new_run=False,
    )
    total_cuts["notes"] = f"run_total:{run_id_clean}"

    embed = summary_embed(
        invoker=ctx.author,
        guild_name=guild_name,
        channel_name=channel_name,
        run_type=run_type,
        new_run=entries <= 1,
        difficulty=difficulty,
        entered_guild_name=entered_guild_name,
        gold=total_gold,
        cuts=total_cuts,
        weekly_count=weekly_count,
        run_id=run_id_clean,
        run_start_est=run_start_est,
        run_total_gold=total_gold,
        run_status=run_status,
    )
    embed.title = "Run Total"
    await ctx.send(embed=embed)


@bot.command(name="runs", aliases=["run_ids"])
async def run_ids_command(ctx: commands.Context, *, entered_guild_name: Optional[str] = None):
    if not entered_guild_name:
        await ctx.send("Usage: `!runs <guild-name|inhouse>`")
        return

    approved = await ensure_user_approved(ctx)
    if not approved:
        return

    invoker = ctx.author
    user_ss = sheets_logger.get_or_create_user_spreadsheet(
        user_id=invoker.id,
        user_name=str(invoker),
    )
    ws = sheets_logger.get_entered_guild_tab_if_exists(user_ss, entered_guild_name)
    if ws is None:
        await ctx.send(f"No tab found for `{entered_guild_name}` in your spreadsheet.")
        return

    rows = ws.get_all_values()
    if len(rows) <= 1:
        await ctx.send(f"No runs found for `{entered_guild_name}`.")
        return

    header = rows[0]
    idx_run_start = header.index("run_start_est") if "run_start_est" in header else None
    idx_notes = header.index("notes") if "notes" in header else None
    idx_status = header.index("run_status") if "run_status" in header else None
    idx_run_id = header.index("run_id") if "run_id" in header else None
    if idx_run_start is None or idx_status is None or (idx_notes is None and idx_run_id is None):
        await ctx.send("Sheet headers missing required run fields.")
        return

    run_map: dict[str, Tuple[str, str]] = {}
    for row in rows[1:]:
        run_id = ""
        if idx_run_id is not None and len(row) > idx_run_id:
            run_id = (row[idx_run_id] or "").strip()
        if not run_id and idx_notes is not None and len(row) > idx_notes:
            run_id = parse_run_id_from_notes(row[idx_notes]) or ""
        if not run_id:
            continue
        run_start = row[idx_run_start] if len(row) > idx_run_start else ""
        run_status = row[idx_status] if len(row) > idx_status else "active"
        run_map[run_id] = (run_start, run_status)

    if not run_map:
        await ctx.send(f"No run IDs found for `{entered_guild_name}`.")
        return

    async with RUN_STATE_LOCK:
        for run_id, agg in RUNS_BY_ID.items():
            if agg.owner_user_id != invoker.id:
                continue
            if _normalize_entered_guild_name(agg.entered_guild_name) != _normalize_entered_guild_name(entered_guild_name):
                continue
            run_map[run_id] = (
                agg.run_start_est.isoformat(timespec="seconds"),
                agg.status,
            )

    sorted_runs = sorted(run_map.items(), key=lambda item: item[1][0])
    lines = [f"- `{rid}` | start `{info[0]}` | status `{info[1]}`" for rid, info in sorted_runs]
    truncated = False
    if len(lines) > 50:
        lines = lines[:50]
        truncated = True
    await ctx.send(
        f"**Run IDs for `{entered_guild_name}`**\n"
        + "\n".join(lines)
        + ("\n...truncated to first 50 runs." if truncated else "")
    )


@bot.command(name="run_status")
async def run_status_command(ctx: commands.Context, run_id: Optional[str] = None, status: Optional[str] = None):
    if not run_id or not status:
        await ctx.send("Usage: `!run_status <RUN-ID> <active|concluded>`")
        return

    new_status = status.strip().lower()
    if new_status not in {"active", "concluded"}:
        await ctx.send("Status must be `active` or `concluded`.")
        return

    approved = await ensure_user_approved(ctx)
    if not approved:
        return

    invoker = ctx.author
    run_id_clean = run_id.strip()

    async with RUN_STATE_LOCK:
        agg = RUNS_BY_ID.get(run_id_clean)
        if not agg:
            await ctx.send(f"Run ID `{run_id_clean}` not found in active bot memory.")
            return
        if agg.owner_user_id != invoker.id:
            await ctx.send("You can only change status for your own runs.")
            return

        agg.status = new_status
        agg.last_update_est = datetime.now(EST)
        scope_key = _build_scope_key(agg.guild_id, agg.entered_guild_name)
        current_for_scope = CURRENT_RUN_BY_SCOPE.get(scope_key)
        if new_status == "concluded" and current_for_scope == run_id_clean:
            CURRENT_RUN_BY_SCOPE.pop(scope_key, None)
        if new_status == "active":
            CURRENT_RUN_BY_SCOPE[scope_key] = run_id_clean

    user_ss = sheets_logger.get_or_create_user_spreadsheet(
        user_id=invoker.id,
        user_name=str(invoker),
    )

    updates_applied = 0
    async with SHEETS_WRITE_LOCK:
        for ws in user_ss.worksheets():
            rows = ws.get_all_values()
            if len(rows) <= 1:
                continue
            header = rows[0]
            if "run_status" not in header or ("run_id" not in header and "notes" not in header):
                continue

            idx_status = header.index("run_status")
            idx_run_id = header.index("run_id") if "run_id" in header else None
            idx_notes = header.index("notes") if "notes" in header else None
            col_status = col_to_a1(idx_status + 1)
            updates = []
            for row_num, row in enumerate(rows[1:], start=2):
                row_run_id = ""
                if idx_run_id is not None and len(row) > idx_run_id:
                    row_run_id = (row[idx_run_id] or "").strip()
                if not row_run_id and idx_notes is not None and len(row) > idx_notes:
                    row_run_id = parse_run_id_from_notes(row[idx_notes]) or ""
                if row_run_id != run_id_clean:
                    continue
                updates.append({"range": f"{col_status}{row_num}", "values": [[new_status]]})

            if updates:
                ws.batch_update(updates, value_input_option="USER_ENTERED")
                updates_applied += len(updates)

    await ctx.send(
        f"Run `{run_id_clean}` marked as `{new_status}`. "
        f"Updated `{updates_applied}` sheet row(s)."
    )


@bot.command(name="backfill_run_ids", hidden=True)
async def backfill_run_ids_command(ctx: commands.Context):
    approved = await ensure_user_approved(ctx)
    if not approved:
        return

    invoker = ctx.author
    user_ss = sheets_logger.get_or_create_user_spreadsheet(
        user_id=invoker.id,
        user_name=str(invoker),
    )

    async with SHEETS_WRITE_LOCK:
        records = []
        for ws in user_ss.worksheets():
            sheets_logger.ensure_header(ws)
            rows = ws.get_all_values()
            if len(rows) <= 1:
                continue

            header = rows[0]
            required = ["run_start_est", "entered_guild_name", "guild_name", "channel_name", "difficulty", "notes", "run_id"]
            if any(col not in header for col in required):
                continue

            idx = {name: header.index(name) for name in required}
            for row_num, row in enumerate(rows[1:], start=2):
                run_id_col = (row[idx["run_id"]] if len(row) > idx["run_id"] else "").strip()
                notes = row[idx["notes"]] if len(row) > idx["notes"] else ""
                parsed_notes_run_id = parse_run_id_from_notes(notes) or ""
                old_run_id = run_id_col or parsed_notes_run_id
                run_type = parse_run_type_from_notes(notes) or ""
                group_key = (
                    old_run_id,
                    row[idx["run_start_est"]] if len(row) > idx["run_start_est"] else "",
                    row[idx["entered_guild_name"]] if len(row) > idx["entered_guild_name"] else "",
                    row[idx["guild_name"]] if len(row) > idx["guild_name"] else "",
                    row[idx["channel_name"]] if len(row) > idx["channel_name"] else "",
                    row[idx["difficulty"]] if len(row) > idx["difficulty"] else "",
                    run_type,
                )
                records.append(
                    {
                        "ws": ws,
                        "row_num": row_num,
                        "idx_run_id": idx["run_id"],
                        "current_run_id": run_id_col,
                        "group_key": group_key,
                    }
                )

        if not records:
            await ctx.send("No eligible rows found for backfill in your spreadsheet.")
            return

        groups: dict[tuple, list[dict]] = {}
        old_id_to_groups: dict[str, set[tuple]] = {}
        for rec in records:
            key = rec["group_key"]
            groups.setdefault(key, []).append(rec)
            old_id = key[0]
            if old_id:
                old_id_to_groups.setdefault(old_id, set()).add(key)

        group_to_new_id: dict[tuple, str] = {}
        now_est = datetime.now(EST)
        for key in groups.keys():
            old_id = key[0]
            if old_id and len(old_id_to_groups.get(old_id, set())) == 1 and is_modern_run_id(old_id):
                group_to_new_id[key] = old_id
            else:
                group_to_new_id[key] = _next_run_id(now_est)

        updates_by_ws: dict[int, dict[str, Any]] = {}
        changes = 0
        for key, group_rows in groups.items():
            target_id = group_to_new_id[key]
            for rec in group_rows:
                if rec["current_run_id"] == target_id:
                    continue
                col = col_to_a1(rec["idx_run_id"] + 1)
                ws_obj = rec["ws"]
                ws_id = getattr(ws_obj, "id", id(ws_obj))
                bucket = updates_by_ws.setdefault(ws_id, {"ws": ws_obj, "updates": []})
                bucket["updates"].append({"range": f"{col}{rec['row_num']}", "values": [[target_id]]})
                changes += 1

        for bucket in updates_by_ws.values():
            ws = bucket["ws"]
            updates = bucket["updates"]
            if updates:
                ws.batch_update(updates, value_input_option="USER_ENTERED")

    if changes == 0:
        await ctx.send("Backfill complete: no run_id changes were needed.")
    else:
        await ctx.send(f"Backfill complete: updated `{changes}` row(s) with stable run IDs.")


@bot.command(name="sheet")
async def sheet_command(ctx: commands.Context):
    if ctx.guild is None:
        await ctx.send("This command must be used in a server (guild), not DMs.")
        return

    approved = await ensure_user_approved(ctx)
    if not approved:
        return

    invoker = ctx.author
    ss = sheets_logger.get_or_create_user_spreadsheet(
        user_id=invoker.id,
        user_name=str(invoker),
    )

    try:
        await invoker.send(f"Your spreadsheet link: {ss.url}")
        await ctx.send("I sent your spreadsheet link via DM.")
    except Exception:
        await ctx.send(f"Your spreadsheet link: {ss.url}")


@bot.command(name="help")
async def help_command(ctx: commands.Context):
    await ctx.send(
        "**RaidCuts Commands**\n"
        "- `!run` -> Start the run form and log one or more entries.\n"
        "- `!sheet` -> Get your personal spreadsheet link.\n"
        "- `!runs <guild-name|inhouse>` -> List run IDs for your sheet tab with start time + status.\n"
        "- `!run_total <RUN-ID>` -> Show total gold and details for one run ID.\n"
        "- `!run_status <RUN-ID> <active|concluded>` -> Mark a run active or concluded.\n"
        "- `!cancel` -> Type during a `!run` prompt flow to abort.\n\n"
        "Admin approvals use slash commands: `/raidcuts approve` and `/raidcuts deny`."
    )


# -------------------------
# Lifecycle
# -------------------------
@bot.event
async def on_ready():
    # Sync slash commands for /raidcuts approve|deny
    try:
        await bot.tree.sync()
        print("Slash commands synced.")
    except Exception as e:
        print(f"Slash command sync failed: {e}")

    print(f"Logged in as {bot.user} (id={bot.user.id})")


bot.run(DISCORD_TOKEN)

