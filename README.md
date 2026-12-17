# Ascend RCE Bot — Website Bridge

This Python bot owns the live Rust Console Edition clan database, Discord roles/channels, active-clans panel, invite codes, and RCON kit delivery. `web_api.py` adds a private HTTP bridge for the Ascend 3X website; it does not create a second clan database.

## Deploy

Deploy this folder as the existing Python bot service and keep its SQLite database on persistent storage. Continue setting the usual bot variables (`DISCORD_TOKEN`, `GUILD_ID`, RCON/server settings, and `DB_PATH` if needed).

Add these service variables:

| Variable | Value |
|---|---|
| `RCE_WEB_API_SECRET` | A private random value at least 32 characters long; use the same value on the website service |
| `RCE_API_HOST` | `0.0.0.0` for a Railway/container service |
| `RCE_API_PORT` | Optional. Defaults to platform `PORT`, then `8081` |
| `DISCORD_ADMIN_ROLE_ID` | The Ascend dashboard admin role ID, matching the website |

Expose the service on the selected port or use the platform's private service URL from the website. Use HTTPS for a public bot-service URL. Do not commit the bridge secret, Discord token, or RCON credentials. The bridge rejects requests unless the shared secret is configured.

The existing `requirements.txt` already includes `aiohttp`. `procfile` continues to run `python bot.py`.

## Ascend 3X profile game-account sync

The `cogs/link.py` cog can mirror each verified `/link` and `/unlink` action to the separate Ascend 3X website. This lets a signed-in user see their linked Rust Console Edition account(s) in the website account overview. Each game-server link is stored separately.

Set these variables on the Ascend RCE Railway service:

| Variable | Value |
|---|---|
| `ASCEND_SITE_URL` | The base URL of your Ascend 3X website, for example `https://your-ascend-site.up.railway.app` |
| `ASCEND_BOT_WEBHOOK_SECRET` | The exact same private value as `BOT_WEBHOOK_SECRET` on the Ascend 3X website service |

On the Ascend 3X Railway service, keep `BOT_WEBHOOK_SECRET` set to a private random value of at least 32 characters. Do not publish or commit this value. Both services must use the exact same secret. After setting the variables, redeploy both services. The sync is best-effort: a temporary website outage will not block a Discord link or unlink command.

## Clan setup and website behavior

1. Register the game server with `/game-server add`.
2. Run `/clan setup` in the Ascend RCE Discord server for that game server. Select the active-clans channel and enable both clan role creation and text-channel creation; website clan creation requires them.
3. Configure the website's `RCE_API_URL` to this service's base URL and set the same `RCE_WEB_API_SECRET`.
4. Sign in on the website and link an in-game name. A user can then create a clan on a configured server; the bot creates its configured Discord role/channel and refreshes the existing active-clans message.
5. A clan manager can create an invite code from the clan details dialog. The code is stored in `clan_invite_codes` and works on the website or with Discord `/clan join <server> <code>`.

The website rejects clan creation until the bot's `/clan setup` has stored an active-clans channel for that game server. If the website and Python service share the same Discord application/token, set `DISCORD_BOT_ENABLED=false` on the website service to avoid two gateway sessions.

## Store kits

The website admin can grant only products configured under Store → Kits. Each product's `gameKit` value is sent as a fixed `kit givetoplayer` command; the bot validates the admin role, game server, and safe kit/player-name characters before sending RCON. It does not expose a general-purpose website RCON command endpoint.

## Bridge routes

The website uses these authenticated routes:

- `GET /v1/health`
- `GET /v1/clans/servers?guildId=...`
- `GET /v1/clans?guildId=...&serverId=...`
- `GET /v1/clans/{clan_id}?guildId=...&serverId=...`
- `POST /v1/clans`
- `POST /v1/clans/join`
- `POST /v1/clans/{clan_id}/invites`
- `POST /v1/kits/give`

All requests require `Authorization: Bearer <RCE_WEB_API_SECRET>`. Keep this credential server-side.


## Rides vehicle delivery

The Rides cog is included at `cogs/dar.py` and loads automatically with the other cogs.
Register a compatible WebRCON server using `/game-server add`, then run `/rides config` and select that server. Use `/rides logs` to choose the Discord channel for Rides activity logs.
The panel controls the service switch, six vehicle types, persistent per-player/per-vehicle cooldowns, and spawn distance.
Players trigger Rides with the configured Rust quick-chat phrase and select a vehicle using the listed quick-chat replies. All enabled vehicles remain listed while on cooldown, with the remaining cooldown shown.

Rides automatic vehicle spawning requires external WebRCON access and server support for `printpos`, `entity.spawn`,
and `inventory.giveto`. It is intentionally unavailable in Nitrado RCE mode, where the bot cannot issue external
live console commands. Success logs use green embeds and are sent to the configured Rides log channel (falling back to the system channel). In-game notices use a purple `[RIDES]` label with a bright green message body (matching the game’s “Let’s Go” success styling), including cooldown notices. Rideable horses do not award low-grade fuel.


## Ascend 3X Gem Shop delivery worker

The `cogs/gem_deliveries.py` cog polls the Ascend 3X website every 5 seconds and processes queued Gem Shop deliveries.
Configure these variables on the Python bot service:

| Variable | Value |
|---|---|
| `ASCEND_SITE_URL` | Base URL of the Ascend 3X website |
| `BOT_WEBHOOK_SECRET` | The same private secret configured on the website |

The bot matches the website's selected server to a registered `/game-server add` entry by server ID or server name.
The item is charged only after the bot confirms the RCON delivery. If RCON times out after a command may have been sent,
the purchase is marked for manual review rather than automatically retried or refunded.
