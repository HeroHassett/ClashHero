"""Shared identifiers. Feature cogs use these keys so config and routing stay consistent."""

from __future__ import annotations

# Per-clan log feeds: key -> human label. Configured with /setup clan-logs.
CLAN_LOG_TYPES: dict[str, str] = {
    # clan
    "clan_achievements": "Clan achievements (level, war/capital league changes)",
    "donations": "Donation log",
    "legend_daily": "Legend attacks daily summary",
    # players
    "join_leave": "Member join / leave",
    "role_change": "Role change",
    "name_change": "Name change",
    "town_hall": "Town Hall upgrade",
    "war_preference": "War preference change",
    "league_change": "League change",
    "legend_battles": "Legend battle feed (every ranked attack/defense)",
    # war
    "war_attacks": "War attack feed",
    "cwl_attacks": "CWL attack feed",
    "war_missed": "War missed attacks",
    "cwl_missed": "CWL missed attacks",
    "war_state": "War start / end announcements",
    "cwl_lineup_change": "CWL lineup changes (each round)",
    # capital
    "capital_contributions": "Capital gold contributions",
    "capital_raids": "Capital raid attacks",
    "capital_summary": "Weekly raid summary",
    # clan games
    "clan_games": "Clan Games progress",
    # progression and clan settings
    "upgrades": "Troop, spell, hero, pet and equipment upgrades",
    "super_troops": "Super troop boosts",
    "clan_settings": "Clan settings changes (description, requirements, labels, ...)",
}

# Server-wide logs. Configured with /setup server-logs.
SERVER_LOG_TYPES: dict[str, str] = {
    "flag_alert": "Flagged player joined a family clan",
    "roster_change": "Roster changes",
    "maintenance": "API maintenance start / end",
    "welcome": "Account linked (welcome)",
}

# Live (auto-edited) message kinds stored in live_messages.kind.
LIVE_KINDS: dict[str, str] = {
    "clan_embed": "Clan overview",
    "war_embed": "Current war",
    "cwl_embed": "CWL round",
    "clan_games": "Clan Games leaderboard",
    "last_seen": "Last seen / activity",
    "legend_board": "Legend leaderboard",
}

# In-game wording for the API's clan setting codes.
CLAN_TYPE_LABELS = {"open": "Anyone can join", "inviteOnly": "Invite only", "closed": "Closed"}
WAR_FREQUENCY_LABELS = {
    "always": "Always",
    "moreThanOncePerWeek": "Twice a week",
    "oncePerWeek": "Once a week",
    "lessThanOncePerWeek": "Rarely",
    "never": "Never",
    "unknown": "Not set",
}

ROLE_NAMES = {"leader": "Leader", "coLeader": "Co-Leader", "admin": "Elder", "member": "Member"}
ROLE_RANK = {"leader": 4, "coLeader": 3, "admin": 2, "member": 1}

# The newest Town Hall in the game. Options that take one accept one more, so the next can be picked
# from its first day. The rest of a game update: docs/self-hosting.md, "What to change after a game update".
NEWEST_TOWN_HALL = 19
MAX_TOWN_HALL = NEWEST_TOWN_HALL + 1

DEFAULT_EMBED_COLOR = 0xE5AC52  # the gold of the logo and cards; red already means a loss or an error

WEBSITE_URL = "https://herohassett.github.io/ClashHero/"  # docs/, as published
COMMANDS_URL = f"{WEBSITE_URL}commands"
# The newest effective date of the privacy policy and the terms (docs/). Both promise a notice of a change:
# /about tells it.
POLICIES_UPDATED = "December 26, 2026"

# Required by Supercell's Fan Content Policy (https://supercell.com/en/fan-content-policy/).
SUPERCELL_DISCLAIMER = (
    "This material is unofficial and is not endorsed by Supercell. For more information see "
    "Supercell's Fan Content Policy: www.supercell.com/fan-content-policy."
)
