# cogs/dar.py
# Rides vehicle delivery for the Ascend RCE bot.
# Requires a server with external WebRCON command support. Nitrado RCE mode
# intentionally refuses automatic spawning because it cannot issue live RCON.
from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
import time
from urllib.parse import quote

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from db import DB_PATH
from helpers.rcon import is_nitrado_rce_mode, NITRADO_RCE_MESSAGE
from cogs.game_servers import send_rcon_command

log = logging.getLogger("AscendRides")

TRIGGER = "d11_quick_chat_orders_slot_5"  # "Let's go!"
REQUEST_TIMEOUT = 20
MAX_COOLDOWN_MINUTES = 10080

VEHICLES = [
    ("minicopter.entity", "Minicopter"),
    ("motorbike", "Motorbike"),
    ("rhib", "RHIB"),
    ("testridablehorse", "Rideable Horse"),
    ("scraptransporthelicopter", "Scrap Transport Helicopter"),
    ("rowboat", "Rowboat"),
]
GAME_BINDS = [
    ("No", "d11_quick_chat_responses_slot_1", "minicopter.entity"),
    ("Go away", "d11_quick_chat_orders_slot_1", "motorbike"),
    ("Goodbye", "d11_quick_chat_responses_slot_6", "rhib"),
    ("Yes", "d11_quick_chat_responses_slot_0", "testridablehorse"),
    ("OK", "d11_quick_chat_responses_slot_2", "scraptransporthelicopter"),
    ("Hurry up!", "d11_quick_chat_orders_slot_7", "rowboat"),
]
VEHICLE_LABEL = dict(VEHICLES)


def _norm(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def _coords(value: object):
    if isinstance(value, dict):
        try:
            xyz = (float(value.get("x", value.get("X"))),
                   float(value.get("y", value.get("Y"))),
                   float(value.get("z", value.get("Z"))))
            return xyz if all(math.isfinite(v) for v in xyz) else None
        except (TypeError, ValueError):
            return None
    match = re.search(r"\(?\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)?", str(value or ""))
    return tuple(map(float, match.groups())) if match else None


def _quote(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


class DarCog(commands.Cog):
    rides = app_commands.Group(name="rides", description="Vehicle rides settings")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.listener_tasks: dict[str, asyncio.Task] = {}
        self.pending: dict[tuple[str, str], dict] = {}
        self.cooldowns: dict[tuple[str, str, str], float] = {}
        self._lock = asyncio.Lock()

    async def cog_load(self):
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS dar_cooldowns (
                    server_id TEXT NOT NULL,
                    player_key TEXT NOT NULL,
                    vehicle TEXT NOT NULL,
                    used_at REAL NOT NULL,
                    PRIMARY KEY (server_id, player_key, vehicle)
                )
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS dar_config (
                    guild_id INTEGER NOT NULL,
                    server_id TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    cooldown_minutes INTEGER NOT NULL DEFAULT 60,
                    spawn_radius REAL NOT NULL DEFAULT 6,
                    vehicles TEXT NOT NULL DEFAULT '{}',
                    log_channel_id TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (guild_id, server_id)
                )
            """)
            columns = {row[1] for row in await (await db.execute("PRAGMA table_info(dar_config)")).fetchall()}
            if "log_channel_id" not in columns:
                await db.execute("ALTER TABLE dar_config ADD COLUMN log_channel_id TEXT NOT NULL DEFAULT ''")
            await db.commit()
        self.bot.loop.create_task(self._start_listeners())

    async def cog_unload(self):
        for task in self.listener_tasks.values():
            task.cancel()
        self.listener_tasks.clear()

    async def _start_listeners(self):
        await self.bot.wait_until_ready()
        if is_nitrado_rce_mode():
            log.warning("Rides listeners disabled: %s", NITRADO_RCE_MESSAGE)
            return
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute("SELECT DISTINCT server_id,rcon_host,rcon_port,rcon_password FROM game_servers")
            servers = await cur.fetchall()
        for server_id, host, port, password in servers:
            self._ensure_listener(str(server_id), str(host), int(port), str(password or ""))

    def _ensure_listener(self, server_id: str, host: str, port: int, password: str):
        task = self.listener_tasks.get(server_id)
        if task and not task.done():
            return
        self.listener_tasks[server_id] = asyncio.create_task(
            self._listen(server_id, host, port, password)
        )

    async def _listen(self, server_id: str, host: str, port: int, password: str):
        try:
            import websockets
        except ImportError:
            log.error("Rides needs the websockets package.")
            return
        pw = quote(password, safe="")
        urls = [
            f"ws://{host}:{port}", f"ws://{host}:{port}/{pw}",
            f"ws://{host}:{port}/?password={pw}", f"ws://{host}:{port}/ws",
            f"ws://{host}:{port}/ws/{pw}",
        ]
        while True:
            connected = False
            for url in urls:
                try:
                    options = dict(open_timeout=10, close_timeout=3, ping_interval=20, ping_timeout=10)
                    try:
                        if "proxy" in __import__("inspect").signature(websockets.connect).parameters:
                            options["proxy"] = None
                    except Exception:
                        pass
                    async with websockets.connect(url, **options) as ws:
                        connected = True
                        async for raw in ws:
                            try:
                                self._process_event(server_id, json.loads(raw))
                            except Exception:
                                log.exception("Rides event parse error")
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    log.debug("Rides listener connection failed (%s): %s", server_id, exc)
                if connected:
                    break
            await asyncio.sleep(30)

    def _process_event(self, server_id: str, data: dict):
        msg_type = str(data.get("Type") or "").casefold()
        raw = str(data.get("Message") or "").strip()
        player = str(data.get("Username") or data.get("username") or data.get("DisplayName") or data.get("displayName") or "").strip()
        trigger = raw
        try:
            inner = json.loads(raw)
            if isinstance(inner, dict):
                player = player or str(inner.get("Username") or inner.get("username") or inner.get("DisplayName") or "")
                trigger = str(inner.get("Message") or inner.get("message") or raw).strip()
        except (ValueError, TypeError):
            pass
        if not player or msg_type not in ("quickchat", "quick_chat", "chat"):
            return
        trigger = trigger.casefold()
        if TRIGGER in trigger:
            asyncio.create_task(self._handle_request(server_id, player))

        # Choice replies are accepted only while a request is pending.
        for label, quickchat_id, shortname in GAME_BINDS:
            if quickchat_id in trigger:
                asyncio.create_task(self._handle_choice(server_id, player, shortname))
                break

    async def _server_rows(self, guild_id: int):
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT server_id,name,rcon_host,rcon_port,rcon_password FROM game_servers WHERE guild_id=? ORDER BY name",
                (guild_id,),
            )
            return [dict(row) for row in await cur.fetchall()]

    async def _server(self, server_id: str):
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT server_id,name,rcon_host,rcon_port,rcon_password,guild_id FROM game_servers WHERE server_id=? LIMIT 1",
                (server_id,),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def _get_config(self, guild_id: int, server_id: str):
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT enabled,cooldown_minutes,spawn_radius,vehicles,log_channel_id FROM dar_config WHERE guild_id=? AND server_id=?",
                (guild_id, server_id),
            )
            row = await cur.fetchone()
        saved = {}
        if row:
            try:
                saved = json.loads(row[3] or "{}")
            except ValueError:
                saved = {}
        return {
            "enabled": bool(row[0]) if row else True,
            "cooldown": max(0, min(MAX_COOLDOWN_MINUTES, int(row[1]))) if row else 60,
            "radius": max(4.0, min(30.0, float(row[2]))) if row else 6.0,
            "vehicles": {key: saved.get(key, True) is not False for key, _ in VEHICLES},
            "log_channel_id": str(row[4] or "") if row and len(row) > 4 else "",
        }

    async def _save_config(self, guild_id: int, server_id: str, cfg: dict):
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO dar_config(guild_id,server_id,enabled,cooldown_minutes,spawn_radius,vehicles,log_channel_id)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(guild_id,server_id) DO UPDATE SET
                enabled=excluded.enabled,cooldown_minutes=excluded.cooldown_minutes,
                spawn_radius=excluded.spawn_radius,vehicles=excluded.vehicles,
                log_channel_id=excluded.log_channel_id
            """, (guild_id, server_id, int(cfg["enabled"]), int(cfg["cooldown"]),
                  float(cfg["radius"]), json.dumps(cfg["vehicles"]), str(cfg.get("log_channel_id") or "")))
            await db.commit()

    async def _send(self, server: dict, command: str):
        if is_nitrado_rce_mode():
            raise RuntimeError(NITRADO_RCE_MESSAGE)
        return await send_rcon_command(server["rcon_host"], int(server["rcon_port"]),
                                       server["rcon_password"], command, timeout=15)

    async def _say(self, server: dict, message: str):
        # Rust chat supports rich text. Keep the [RIDES] tag purple and render
        # the message body in the same bright green success style as the
        # game's "Let's Go" notification. Padding keeps it visible in chat.
        message = re.sub(
            r'^(<b><color=#b266ff>\[RIDES\]</color></b>)\s*(.*)$',
            r'\1 <color=#00FF00>\2</color>',
            message,
            flags=re.DOTALL,
        )
        msg = ("\n" * 12) + message
        try:
            await self._send(server, f'say "<b>{_quote(msg)}</b>"')
        except Exception:
            log.debug("Unable to send Rides in-game message", exc_info=True)

    async def _server_by_name(self, guild_id: int, server_name: str):
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT server_id FROM game_servers WHERE guild_id=? AND name=? LIMIT 1",
                (guild_id, server_name),
            )
            row = await cur.fetchone()
        return str(row[0]) if row else None

    async def _grid_for_position(self, server: dict, position):
        """Convert world coordinates to a Rust map grid when serverinfo exposes map size."""
        x, _y, z = position
        try:
            info = str(await self._send(server, "serverinfo") or "")
            match = re.search(r"(?:world\s*size|worldsize|map\s*size)\s*[:=]\s*(\d{3,6})", info, re.I)
            if not match:
                return f"Grid unavailable (X {x:.1f}, Z {z:.1f})"
            map_size = float(match.group(1))
            cell_size = 150.0
            columns = max(1, int(math.ceil(map_size / cell_size)))
            col = max(0, min(columns - 1, int((x + map_size / 2) // cell_size)))
            row = max(0, min(columns - 1, int((z + map_size / 2) // cell_size)))
            letters = ""
            n = col
            while True:
                letters = chr(65 + (n % 26)) + letters
                n = n // 26 - 1
                if n < 0:
                    break
            return f"{letters}{row + 1}"
        except Exception:
            return f"Grid unavailable (X {x:.1f}, Z {z:.1f})"

    async def _log(self, guild_id: int, server_name: str, title: str, description: str):
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return
        embed = discord.Embed(title=f"RIDES — {title}", description=description, color=0x57C785)
        embed.timestamp = discord.utils.utcnow()
        cfg = await self._get_config(guild_id, str((await self._server_by_name(guild_id, server_name)) or ""))
        channel_id = cfg.get("log_channel_id") if cfg else ""
        channel = guild.get_channel(int(channel_id)) if channel_id and str(channel_id).isdigit() else None
        channel = channel or guild.system_channel
        if channel:
            try:
                await channel.send(embed=embed)
            except discord.HTTPException:
                pass

    async def _handle_request(self, server_id: str, player: str):
        server = await self._server(server_id)
        if not server:
            return
        guild_id = int(server["guild_id"])
        cfg = await self._get_config(guild_id, server_id)
        if not cfg["enabled"]:
            await self._say(server, "<b><color=#b266ff>[RIDES]</color></b> Rides is currently disabled.")
            return
        choices = [(key, label) for key, label in VEHICLES if cfg["vehicles"].get(key)]
        if not choices:
            await self._say(server, "<b><color=#b266ff>[RIDES]</color></b> No vehicles are currently available.")
            return
        key = (server_id, _norm(player))
        existing = self.pending.get(key)
        if existing and existing["expires"] > time.time():
            await self._say(server, f"<b><color=#b266ff>[RIDES]</color></b> {player}, choose one of the vehicles already listed.")
            return
        now = time.time()
        cooldowns = {}
        async with aiosqlite.connect(DB_PATH) as db:
            for shortname, label in choices:
                cur = await db.execute(
                    "SELECT used_at FROM dar_cooldowns WHERE server_id=? AND player_key=? AND vehicle=?",
                    (server_id, _norm(player), shortname),
                )
                row = await cur.fetchone()
                last = float(row[0]) if row else 0.0
                cooldowns[shortname] = max(0, last + cfg["cooldown"] * 60 - now)
        prompt_parts = []
        for label, qc, shortname in GAME_BINDS:
            if shortname not in {v for v, _ in choices}:
                continue
            remain = cooldowns.get(shortname, 0)
            if remain > 0:
                mins, secs = divmod(int(remain), 60)
                prompt_parts.append(f"{label} ({VEHICLE_LABEL[shortname]} — cooldown {mins}m {secs}s)")
            else:
                prompt_parts.append(f"{label} ({VEHICLE_LABEL[shortname]} — ready)")
        prompt = " | ".join(prompt_parts)
        self.pending[key] = {"expires": now + REQUEST_TIMEOUT, "vehicles": [v for v, _ in choices]}
        await self._say(server, f"<b><color=#b266ff>[RIDES]</color></b> Choose a ride: {prompt}")
        await self._log(guild_id, server["name"], "Prompt Sent",
                        f"Vehicle choices announced for **{player}** on **{server['name']}**.")

    async def _handle_choice(self, server_id: str, player: str, shortname: str):
        key = (server_id, _norm(player))
        request = self.pending.get(key)
        if not request:
            return
        if request["expires"] < time.time():
            self.pending.pop(key, None)
            return
        if shortname not in request["vehicles"]:
            return
        server = await self._server(server_id)
        if not server:
            return
        guild_id = int(server["guild_id"])
        cfg = await self._get_config(guild_id, server_id)
        label = VEHICLE_LABEL[shortname]
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT used_at FROM dar_cooldowns WHERE server_id=? AND player_key=? AND vehicle=?",
                (server_id, _norm(player), shortname),
            )
            cooldown_row = await cur.fetchone()
        last_used = float(cooldown_row[0]) if cooldown_row else 0.0
        remaining = last_used + cfg["cooldown"] * 60 - time.time()
        if remaining > 0:
            mins, secs = divmod(int(remaining), 60)
            await self._say(server, f"<b><color=#b266ff>[RIDES]</color></b> {label} is on cooldown for {mins}m {secs}s. Choose another listed ride if available.")
            return
        self.pending.pop(key, None)
        try:
            position_raw = await self._send(server, f'printpos "{_quote(player)}"')
            position = _coords(position_raw)
            if not position:
                raise RuntimeError("Could not read the player's current position. Confirm they are online and that printpos is supported.")
            angle = random.random() * math.tau
            radius = cfg["radius"]
            x = position[0] + math.cos(angle) * radius
            y = position[1] + 0.5
            z = position[2] + math.sin(angle) * radius
            spawn_cmd = f"entity.spawn {shortname} ({x:.2f},{y:.2f},{z:.2f})"
            result = str(await self._send(server, spawn_cmd) or "")
            if re.search(r"error|failed|unknown|invalid|exception|not found", result, re.I):
                raise RuntimeError(result[:250] or "Vehicle spawn command failed.")
            fuel_amount = 0 if shortname == "testridablehorse" else 150
            fuel_failed = False
            if fuel_amount:
                fuel_cmd = f'inventory.giveto "{_quote(player)}" lowgradefuel {fuel_amount}'
                fuel_result = str(await self._send(server, fuel_cmd) or "")
                fuel_failed = bool(re.search(r"error|failed|unknown|invalid|exception|not found|no player", fuel_result, re.I))
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    """INSERT INTO dar_cooldowns(server_id,player_key,vehicle,used_at)
                       VALUES(?,?,?,?) ON CONFLICT(server_id,player_key,vehicle)
                       DO UPDATE SET used_at=excluded.used_at""",
                    (server_id, _norm(player), shortname, time.time()),
                )
                await db.commit()
            grid = await self._grid_for_position(server, position)
            reward_text = ("Low-grade fuel reward could not be granted." if fuel_failed
                           else (f"You received {fuel_amount} low-grade fuel." if fuel_amount else "No low-grade fuel is awarded for horse rides."))
            await self._say(server, f"<b><color=#b266ff>[RIDES]</color></b> {label} spawned for {player} at {grid}. {reward_text}")
            await self._log(guild_id, server["name"], "Vehicle Spawned",
                            f"**In-game user:** {player}\n**Vehicle:** {label}\n**Grid:** {grid}\n**Server:** {server['name']}\n**Low-grade fuel:** {fuel_amount if not fuel_failed else 'Delivery failed'}.")
        except Exception as exc:
            await self._say(server, f"<b><color=#b266ff>[RIDES]</color></b> Vehicle spawn failed for {player}: {str(exc)[:180]}")
            await self._log(guild_id, server["name"], "Spawn Failed",
                            f"Could not spawn **{label}** for **{player}** on **{server['name']}**.\nReason: `{str(exc)[:500]}`")

    async def _server_choices(self, inter: discord.Interaction, current: str):
        rows = await self._server_rows(inter.guild_id) if inter.guild_id else []
        return [app_commands.Choice(name=r["name"][:100], value=r["server_id"])
                for r in rows if current.casefold() in r["name"].casefold()][:25]

    @rides.command(name="config", description="Open the Rides configuration panel")
    @app_commands.describe(server="Registered game server")
    async def dar_config(self, inter: discord.Interaction, server: str):
        if not inter.guild or not isinstance(inter.user, discord.Member) or not inter.user.guild_permissions.administrator:
            await inter.response.send_message("Administrator permission required.", ephemeral=True)
            return
        rows = await self._server_rows(inter.guild_id)
        selected = next((r for r in rows if r["server_id"] == server), None)
        if not selected:
            await inter.response.send_message("Server not found. Add it with `/game-server add` first.", ephemeral=True)
            return
        self._ensure_listener(server, selected["rcon_host"], int(selected["rcon_port"]), selected["rcon_password"])
        await self._show_panel(inter, server, selected["name"], edit=False)

    @dar_config.autocomplete("server")
    async def dar_config_autocomplete(self, inter: discord.Interaction, current: str):
        return await self._server_choices(inter, current)

    @rides.command(name="logs", description="Set the Discord channel for Rides activity logs")
    @app_commands.describe(server="Registered game server", channel="Discord text channel for Rides logs")
    async def rides_logs(self, inter: discord.Interaction, server: str, channel: discord.TextChannel):
        if not inter.guild or not isinstance(inter.user, discord.Member) or not inter.user.guild_permissions.administrator:
            await inter.response.send_message("Administrator permission required.", ephemeral=True)
            return
        selected = next((r for r in await self._server_rows(inter.guild_id) if r["server_id"] == server), None)
        if not selected:
            await inter.response.send_message("Server not found. Add it with `/game-server add` first.", ephemeral=True)
            return
        cfg = await self._get_config(inter.guild_id, server)
        cfg["log_channel_id"] = str(channel.id)
        await self._save_config(inter.guild_id, server, cfg)
        await inter.response.send_message(f"Rides logs for **{selected['name']}** will be posted in {channel.mention}.", ephemeral=True)

    @rides_logs.autocomplete("server")
    async def rides_logs_autocomplete(self, inter: discord.Interaction, current: str):
        return await self._server_choices(inter, current)

    async def _show_panel(self, inter, server_id: str, server_name: str, edit: bool):
        cfg = await self._get_config(inter.guild_id, server_id)
        count = sum(cfg["vehicles"].values())
        logs_label = f"<#{cfg['log_channel_id']}>" if cfg.get("log_channel_id") else "System channel"
        embed = discord.Embed(
            title=f"Rides — {'ENABLED' if cfg['enabled'] else 'DISABLED'}",
            description=(f"**Server:** {server_name}\n"
                         f"**Service:** {'ONLINE' if cfg['enabled'] and count else 'OFFLINE'}\n"
                         f"**Enabled vehicles:** {count}/{len(VEHICLES)}\n"
                         f"**Cooldown:** {cfg['cooldown']} minutes per player and vehicle\n"
                         f"**Spawn distance:** {cfg['radius']}m\n"
                         f"**Logs channel:** {logs_label}"),
            color=0x57C785,
        )
        for shortname, label in VEHICLES:
            embed.add_field(name=label, value="Enabled" if cfg["vehicles"][shortname] else "Disabled", inline=True)
        view = DarConfigView(self, inter.user.id, inter.guild_id, server_id, server_name, cfg)
        if edit:
            await inter.response.edit_message(embed=embed, view=view)
        else:
            await inter.response.send_message(embed=embed, view=view, ephemeral=True)


class DarConfigView(discord.ui.View):
    def __init__(self, cog: DarCog, owner_id: int, guild_id: int, server_id: str, server_name: str, cfg: dict):
        super().__init__(timeout=900)
        self.cog, self.owner_id, self.guild_id = cog, owner_id, guild_id
        self.server_id, self.server_name = server_id, server_name
        self.cfg = cfg

        for shortname, label in VEHICLES:
            button = discord.ui.Button(
                label=f"{'Disable' if cfg['vehicles'][shortname] else 'Enable'} {label}",
                style=discord.ButtonStyle.success if cfg["vehicles"][shortname] else discord.ButtonStyle.secondary,
                row=0 if VEHICLES.index((shortname, label)) < 3 else 1,
            )
            async def toggle(inter: discord.Interaction, key=shortname):
                if not await self._authorized(inter):
                    return
                self.cfg["vehicles"][key] = not self.cfg["vehicles"][key]
                await self.cog._save_config(self.guild_id, self.server_id, self.cfg)
                await self._refresh(inter)
            button.callback = toggle
            self.add_item(button)

        master = discord.ui.Button(label="Disable Rides" if cfg["enabled"] else "Enable Rides",
                                   style=discord.ButtonStyle.danger if cfg["enabled"] else discord.ButtonStyle.success, row=2)
        async def toggle_master(inter):
            if not await self._authorized(inter): return
            self.cfg["enabled"] = not self.cfg["enabled"]
            await self.cog._save_config(self.guild_id, self.server_id, self.cfg)
            await self._refresh(inter)
        master.callback = toggle_master
        self.add_item(master)

        settings = discord.ui.Button(label="Timer & Distance", style=discord.ButtonStyle.primary, row=2)
        async def settings_callback(inter):
            if not await self._authorized(inter): return
            await inter.response.send_modal(DarSettingsModal(self))
        settings.callback = settings_callback
        self.add_item(settings)

        reset = discord.ui.Button(label="Reset Defaults", style=discord.ButtonStyle.danger, row=2)
        async def reset_callback(inter):
            if not await self._authorized(inter): return
            self.cfg = {"enabled": True, "cooldown": 60, "radius": 6.0,
                        "vehicles": {key: True for key, _ in VEHICLES}}
            await self.cog._save_config(self.guild_id, self.server_id, self.cfg)
            await self._refresh(inter)
        reset.callback = reset_callback
        self.add_item(reset)

    async def _authorized(self, inter):
        if inter.user.id != self.owner_id and not (isinstance(inter.user, discord.Member) and inter.user.guild_permissions.administrator):
            await inter.response.send_message("You cannot edit this Rides panel.", ephemeral=True)
            return False
        return True

    async def _refresh(self, inter):
        # Rebuild the view so button labels/styles reflect current settings.
        await self.cog._show_panel(inter, self.server_id, self.server_name, edit=True)


class DarSettingsModal(discord.ui.Modal, title="Rides Timer & Distance"):
    cooldown = discord.ui.TextInput(label="Cooldown in minutes (0-10080)", default="60", max_length=5)
    radius = discord.ui.TextInput(label="Spawn distance in meters (4-30)", default="6", max_length=5)

    def __init__(self, view: DarConfigView):
        super().__init__()
        self.parent_view = view
        self.cooldown.default = str(view.cfg["cooldown"])
        self.radius.default = str(view.cfg["radius"])

    async def on_submit(self, inter: discord.Interaction):
        if inter.user.id != self.parent_view.owner_id and not (isinstance(inter.user, discord.Member) and inter.user.guild_permissions.administrator):
            await inter.response.send_message("You cannot edit this Rides panel.", ephemeral=True)
            return
        try:
            cooldown = int(str(self.cooldown.value))
            radius = float(str(self.radius.value))
            if not 0 <= cooldown <= MAX_COOLDOWN_MINUTES or not 4 <= radius <= 30:
                raise ValueError
        except ValueError:
            await inter.response.send_message("Cooldown must be 0–10080 minutes and distance must be 4–30 meters.", ephemeral=True)
            return
        self.parent_view.cfg["cooldown"] = cooldown
        self.parent_view.cfg["radius"] = radius
        await self.parent_view.cog._save_config(self.parent_view.guild_id, self.parent_view.server_id, self.parent_view.cfg)
        await self.parent_view.cog._show_panel(inter, self.parent_view.server_id, self.parent_view.server_name, edit=False)


async def setup(bot: commands.Bot):
    await bot.add_cog(DarCog(bot))
