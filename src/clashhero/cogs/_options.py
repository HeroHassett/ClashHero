"""The texts of the options that many commands have: the same option says the same everywhere.

Discord shows them while somebody fills in a command: 100 characters at most, and on a phone only about the
first 45. So first comes what the option is for, then what happens without it."""

from __future__ import annotations

from clashhero.repos import capital

NEEDED_CLAN_OPTION = "Clan tag or alias"  # where the command can't do without it
CLAN_OPTION = "Clan tag or alias (default: this channel's clan, or the server's only clan)"
CLANS_OPTION = "Clan tags or aliases, separated by spaces (default: every clan of this server)"

NEEDED_PLAYER_OPTION = "Player tag, or pick one from the list"  # for commands that only take a tag
# One account (resolve_player) ...
PLAYER_OPTION = "Player tag, name or @mention (default: your default account)"
USER_OPTION = "Whose account to show: their default one, unless you also give a player (default: yours)"
# ... or all of somebody's accounts together (resolve_player_tags).
PLAYERS_OPTION = "Player tag, name or @mention (default: all your linked accounts)"
USERS_OPTION = "Whose accounts to show, all of them together (default: yours)"
ACCOUNT_OPTION = "One of your linked accounts"

CHANNEL_OPTION = "Where to post it (default: this channel)"
SEASON_OPTION = "Which season (default: this season)"


def games_cap_option() -> str:
    """With the limit of today: a game update may change it (docs/self-hosting.md)."""
    return f"Most points a player can get, when an event raises it (default: {capital.GAMES_PLAYER_CAP:,})"
