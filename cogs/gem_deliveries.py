# cogs/gem_deliveries.py
"""Near-real-time Gem Shop delivery worker for the Ascend 3X website."""

from __future__ import annotations

import asyncio
import logging
import os
import re

import aiohttp
import aiosqlite
from discord.ext import commands

from db import DB_PATH
from cogs.game_servers import send_rcon_command

log = logging.getLogger("AscendGemDeliveries")
POLL_SECONDS = 5


class GemDeliveriesCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._task: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None

    async def cog_load(self):
        self._task = asyncio.create_task(self._worker())

    async def cog_unload(self):
        if self._task:
            self._task.cancel()
        if self._session and not self._session.closed:
            await self._session.close()

    def _settings(self):
        base = os.getenv("ASCEND_SITE_URL", "").strip().rstrip("/")
        secret = (os.getenv("BOT_WEBHOOK_SECRET", "").strip()
                  or os.getenv("ASCEND_BOT_WEBHOOK_SECRET", "").strip())
        return base, secret

    async def _post_result(self, base: str, secret: str, purchase_id: str,
                           status: str, response: str = "", error: str = ""):
        assert self._session
        async with self._session.post(
            f"{base}/api/bot/gem-deliveries/{purchase_id}/result",
            json={"status": status, "response": response[:1000], "error": error[:500]},
            headers={"x-ascend-secret": secret},
        ) as result:
            if result.status >= 400:
                log.error("Website rejected Gem delivery result for %s: HTTP %s %s",
                          purchase_id, result.status, (await result.text())[:300])

    async def _find_server(self, job: dict):
        server_id = str(job.get("serverId") or "")
        server_name = str(job.get("serverName") or "")
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """SELECT server_id,name,rcon_host,rcon_port,rcon_password
                   FROM game_servers
                   WHERE server_id=? OR lower(name)=lower(?)
                   ORDER BY CASE WHEN server_id=? THEN 0 ELSE 1 END
                   LIMIT 1""",
                (server_id, server_name, server_id),
            )
            row = await cur.fetchone()
        return dict(row) if row else None

    async def _deliver(self, base: str, secret: str, job: dict):
        purchase_id = str(job.get("purchaseId") or "")
        player = str(job.get("playerName") or "").strip()
        item = str(job.get("itemName") or "").strip()
        amount = int(job.get("amount") or 0)
        if not purchase_id:
            return
        if (not re.fullmatch(r"[A-Za-z0-9 _.-]{1,64}", player)
                or not re.fullmatch(r"[A-Za-z0-9_./:-]{1,100}", item)
                or amount < 1 or amount > 100000):
            await self._post_result(base, secret, purchase_id, "failed",
                                    error="The delivery request contains invalid player, item, or amount data.")
            return

        server = await self._find_server(job)
        if not server or not server.get("rcon_host") or not server.get("rcon_port"):
            await self._post_result(base, secret, purchase_id, "failed",
                                    error=f"No configured bot RCON server matches {job.get('serverName') or job.get('serverId')}.")
            return

        command = f'inventory.giveto "{player}" {item} {amount}'
        try:
            response = str(await send_rcon_command(
                server["rcon_host"], int(server["rcon_port"]),
                server["rcon_password"] or "", command, timeout=15,
            ) or "")
        except (TimeoutError, asyncio.TimeoutError) as exc:
            # A timeout after sending is ambiguous. Never replay or refund automatically.
            await self._post_result(base, secret, purchase_id, "unconfirmed",
                                    error=f"RCON timed out after the delivery command may have been sent: {exc}")
            return
        except Exception as exc:
            # The sender protects against replay after a possibly-sent command.
            message = str(exc)
            if "after send" in message.lower() or "timed out" in message.lower():
                await self._post_result(base, secret, purchase_id, "unconfirmed",
                                        error=f"Delivery result is ambiguous: {message}")
            else:
                await self._post_result(base, secret, purchase_id, "failed", error=message)
            return

        if re.search(r"error|failed|unknown|invalid|exception|not found|no player", response, re.I):
            await self._post_result(base, secret, purchase_id, "failed",
                                    response=response, error=response or "The game server rejected the delivery command.")
            return

        await self._post_result(base, secret, purchase_id, "delivered", response=response)
        log.info("Delivered Gem Shop purchase %s: %s x%s to %s on %s",
                 purchase_id, item, amount, player, server["name"])

    async def _worker(self):
        await self.bot.wait_until_ready()
        base, secret = self._settings()
        if not base or not secret:
            log.warning("Gem delivery worker is disabled: set ASCEND_SITE_URL and BOT_WEBHOOK_SECRET.")
            return
        timeout = aiohttp.ClientTimeout(total=20)
        self._session = aiohttp.ClientSession(timeout=timeout)
        try:
            while not self.bot.is_closed():
                try:
                    async with self._session.get(
                        f"{base}/api/bot/gem-deliveries/pending",
                        headers={"x-ascend-secret": secret},
                    ) as response:
                        if response.status >= 400:
                            log.error("Gem delivery poll returned HTTP %s: %s",
                                      response.status, (await response.text())[:300])
                        else:
                            data = await response.json()
                            for job in data.get("jobs", []):
                                await self._deliver(base, secret, job)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("Gem delivery poll failed")
                await asyncio.sleep(POLL_SECONDS)
        finally:
            if self._session and not self._session.closed:
                await self._session.close()


async def setup(bot: commands.Bot):
    await bot.add_cog(GemDeliveriesCog(bot))
