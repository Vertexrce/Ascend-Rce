from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands


class Say(commands.Cog):
    """Admin-only slash command for sending a message as the bot."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="say",
        description="Send a message as the bot in a Discord channel.",
    )
    @app_commands.describe(
        channel="The channel where the bot should send the message.",
        message="The message the bot should send.",
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def say(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        message: app_commands.Range[str, 1, 2000],
    ) -> None:
        # Avoid unintended @everyone, @here, or user/role notifications.
        await channel.send(
            message,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await interaction.response.send_message(
            f"Message sent in {channel.mention}.",
            ephemeral=True,
        )

    @say.error
    async def say_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        if isinstance(error, app_commands.MissingPermissions):
            response = "You need Discord Administrator permission to use this command."
        else:
            response = "I couldn't send that message. Check that I can view and send messages in the selected channel."

        if interaction.response.is_done():
            await interaction.followup.send(response, ephemeral=True)
        else:
            await interaction.response.send_message(response, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Say(bot))
