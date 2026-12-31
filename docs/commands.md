---
title: ClashHero Commands
---

# ClashHero commands

Type `/` in Discord to use these. `<options>` are needed, `[options]` are not. Times you type are in
UTC unless the option says otherwise. 🔒 marks commands for managers: they need **Manage Server** or the
matching role set with `/config roles`.

**Set up your server in 4 steps**

1. `/setup clan`: link your clan
2. `/logs panel`: post joins, donations and wars in a channel
3. `/reminders create`: ping members with attacks left
4. `/link create`: members link their accounts

**All commands by topic**

<div class="topics">
<ul style="columns: 3 8.5em">
<li style="margin-top: 0"><a href="#server-setup">Server setup</a></li>
<li><a href="#accounts">Accounts</a></li>
<li><a href="#logs">Logs</a></li>
<li><a href="#live-messages">Live messages</a></li>
<li><a href="#reminders">Reminders</a></li>
<li><a href="#to-do-and-activity">To-do and activity</a></li>
<li><a href="#scheduled-boards">Scheduled boards</a></li>
<li><a href="#legends-and-ranked">Legends and ranked</a></li>
<li><a href="#push-events">Push events</a></li>
<li><a href="#war">War</a></li>
<li><a href="#clan-war-league">Clan War League</a></li>
<li><a href="#clan-capital">Clan Capital</a></li>
<li><a href="#clan-games">Clan Games</a></li>
<li><a href="#clan-and-player-info">Clan and player info</a></li>
<li><a href="#family-summaries">Family summaries</a></li>
<li><a href="#armies-and-super-troops">Armies and Super Troops</a></li>
<li><a href="#rosters">Rosters</a></li>
<li><a href="#bases">Bases</a></li>
<li><a href="#clan-requirements">Clan requirements</a></li>
<li><a href="#bans-and-strikes">Bans and strikes</a></li>
<li><a href="#autoroles-and-nicknames">Autoroles and nicknames</a></li>
<li><a href="#exports">Exports</a></li>
<li><a href="#about-status-and-privacy">About, status and privacy</a></li>
</ul>
</div>

## Server setup

Link clans, choose manager roles, check permissions

| Command | What it does |
| --- | --- |
| `/setup clan <clan_tag> [channel]` | 🔒 Link a clan to this server |
| `/setup list` | Show linked clans and enabled features |
| `/debug` | Check the bot's permissions here and everywhere it posts |
| `/config roles [bot_manager] [roster_manager] [links_manager] [flags_manager] [clear]` | 🔒 Choose which roles manage the bot, rosters, links and flags |
| `/alias list` | List clan aliases |
| `/alias remove <clan>` | 🔒 Remove a clan's alias |
| `/alias set <clan> <alias>` | 🔒 Give a clan a short alias (e.g. AH2) |
| `/category list` | Show clans grouped by category |
| `/category set <clan> [category] [order]` | 🔒 Put a clan in a category (leave empty to clear) |
| `/config color <color>` | 🔒 Set the color of ClashHero's posts in this server, e.g. #FF8800 |
| `/config show` | Show this server's manager roles and color |
| `/setup channel [clan] [channel]` | 🔒 Set or clear a channel's default clan |
| `/setup remove-clan <clan>` | 🔒 Unlink a clan and stop its logs and live messages |

## Accounts

Link and verify accounts, see who owns one

| Command | What it does |
| --- | --- |
| `/link create <player_tag> [user] [is_default]` | Link a Clash account to yourself (Links Managers: or to someone else) |
| `/link default <player_tag>` | Choose which account is shown when you don't name one |
| `/link delete <player_tag>` | Unlink a Clash account |
| `/link list [clan]` | Show which clan members are linked |
| `/profile [user]` | Show a user's linked accounts |
| `/verify <player_tag> <token>` | Verify you own an account with its API token |
| `/whois <player_tag>` | Who owns a Clash account, plus its previous names |

## Logs

Joins, donations, upgrades and wars, posted as they happen

| Command | What it does |
| --- | --- |
| `/logs panel [clan]` | 🔒 Switch logs on or off from menus (only you see it) |
| `/logs clan <clan> <log_type> [channel] [ping_role] [clear_ping] [color] [disable]` | 🔒 Enable or disable a clan log in a channel |
| `/logs list` | Show configured logs |
| `/logs server <log_type> [channel] [disable]` | 🔒 Enable or disable a server-wide log |

## Live messages

One message that keeps itself up to date: clan, war, CWL

| Command | What it does |
| --- | --- |
| `/live war [clan] [channel]` | 🔒 Post the clan's current war and keep it up to date |
| `/live clan [clan] [channel]` | 🔒 Post a clan overview and keep it up to date |
| `/live clan-games [clan] [channel] [cap]` | 🔒 Post a Clan Games leaderboard and keep it up to date |
| `/live cwl [clan] [channel]` | 🔒 Post the clan's current CWL round and keep it up to date |
| `/live last-seen [clan] [channel]` | 🔒 Post when each member was last active and keep it up to date |
| `/live list` | List this server's live messages |
| `/live remove <kind> [clan]` | 🔒 Stop a live message and delete it |

## Reminders

Ping members who still have attacks left

| Command | What it does |
| --- | --- |
| `/reminders create <type> <duration> [message] [clans] [channel] [exclude_participant_list] [min_th] [max_th] [clan_roles] [war_type] [games_below] [raid_min_left]` | 🔒 Ping members before an event ends, if they have attacks (or Clan Games points) left |
| `/reminders config <type> [role] [mode]` | 🔒 Choose by role who gets pinged |
| `/reminders delete <id>` | 🔒 Delete a reminder |
| `/reminders edit <id> [duration] [message] [channel] [clans] [exclude_participant_list] [min_th] [max_th] [clan_roles] [war_type] [games_below] [raid_min_left]` | 🔒 Edit a reminder (0 or "any" clears a filter) |
| `/reminders list [type]` | List this server's reminders |
| `/reminders now <type> [message] [clans]` | 🔒 Ping members right now, if they have attacks (or Clan Games points) left |

## To-do and activity

What you still have to do, and who has gone quiet

| Command | What it does |
| --- | --- |
| `/todo [user]` | What your linked accounts still have to do right now |
| `/inactive [clan] [days] [ping]` | Clan members who haven't been seen for a while |

## Scheduled boards

Rankings posted every day, week or season

| Command | What it does |
| --- | --- |
| `/autoboard create <board> <schedule> [channel] [clans] [time] [weekday] [interval]` | 🔒 Post a board on a schedule, or one that keeps itself up to date |
| `/autoboard delete <board_id>` | 🔒 Stop and remove a board |
| `/autoboard list` | Scheduled and live boards in this server |
| `/autoboard post-now <board_id>` | 🔒 Post a board right now (a live board: refresh it) |

## Legends and ranked

Legend days and seasons, armies, alerts, leaderboards

| Command | What it does |
| --- | --- |
| `/legends day [player] [user] [day_offset]` | A player's ranked attacks and defenses for a legend day |
| `/legends logs [player] [user] [season] [details] [levels]` | Day-by-day legend stats for a season |
| `/legends leaderboard [clans] [season]` | Legend ranking across this server's clans: today's, or a past season's final standings |
| `/track add <player> [destination] [channel] [attacks] [defenses] [ping_role] [reminder]` | Get an alert after every ranked attack/defense of a player |
| `/legendboard add <player>` | 🔒 Add a player to the leaderboard |
| `/legendboard disable` | 🔒 Stop the live legend leaderboard and delete its message |
| `/legendboard import <clan> [mode]` | 🔒 Add a clan's ranked members (Dragon League 28 or higher) to the leaderboard |
| `/legendboard list` | Players on the leaderboard |
| `/legendboard post` | 🔒 Refresh (or re-post) the live leaderboard now |
| `/legendboard remove <player>` | 🔒 Remove a player from the leaderboard |
| `/legendboard setchannel <channel>` | 🔒 Post the live legend leaderboard in a channel |
| `/legends armies [player] [user] [day_offset] [side]` | Armies a player faced or used on a legend day (below Legend League I: the whole week) |
| `/legends clan [clan] [season]` | A clan's legend leaderboard: today's, or a past season's final standings |
| `/legends history [player] [user]` | A player's legend results across seasons |
| `/legends week [player] [user] [weeks_ago]` | A player's ranked week (weekly tournaments) |
| `/top clans [location]` | Top clans globally or in a country |
| `/top players [location] [show_clans]` | Top players globally or in a country |
| `/top today <mode> [min_battles]` | Best offense or defense today among tracked players |
| `/track edit <player> [attacks] [defenses] [channel] [ping_role] [clear_ping] [reminder]` | Change alerts for a player (what you leave empty stays as it is) |
| `/track list` | List your alerts (managers also see those in this server's channels) |
| `/track remove <player>` | Stop alerts for a player |

## Push events

Prizes for the clan's best finishes of a legend season

New to this? The [Push event guide](push-event-guide.md) goes through it step by step.

| Command | What it does |
| --- | --- |
| `/pushevent create <leaders_channel> [channel] [clan] [season] [players] [cwl_check]` | 🔒 Set up prizes for a season's best finishes in the clan |
| `/pushevent results [event]` | 🔒 Who won what, who didn't qualify and why (only you see it) |
| `/pushevent place <player> [event]` | A player's place and prize, or every rule they broke (only you see it) |
| `/pushevent add <players> [event]` | 🔒 Add players to a push event |
| `/pushevent decide <player> <decision> [reason] [event]` | 🔒 Count or skip a player, whatever the rules say |
| `/pushevent delete [event]` | 🔒 Delete a push event and its standings post |
| `/pushevent edit [channel] [leaders_channel] [cwl_check] [event]` | 🔒 Change a push event's prizes, days, note or channels |
| `/pushevent remove <player> [event]` | 🔒 Take a player out of a push event |

## War

The current war, target calls, three-star rates, past wars

| Command | What it does |
| --- | --- |
| `/war current [clan]` | Score, timers and Town Hall matchup of the current war |
| `/war remaining [clan] [type] [war] [player] [user] [mention]` | Who still has war attacks left, or who missed them |
| `/stats attacks [clans] [period] [war_type] [town_hall] [min_attacks]` | Three-star rate of each player's war attacks |
| `/caller assign <position> [player] [note] [clan]` | Claim an enemy base in the current war |
| `/caller clear [position] [clan]` | Remove a claim (or all claims) in the current war |
| `/caller list [clan]` | Show claimed bases in the current war |
| `/stats defense [clans] [period] [war_type] [town_hall]` | How often each player's base held in war (not tripled) |
| `/war history [player] [user] [period] [war_type]` | A player's war attacks and defenses: stars, three-star rate, recent attacks |
| `/war lineup [clan]` | Both lineups with hero levels and the best attack on each base (CWL: the next round) |
| `/war log [clan] [count]` | Recent war results from the in-game war log |

## Clan War League

Standings, rounds, stars and missed attacks

New to this? The [CWL guide](cwl-guide.md) goes through it step by step.

| Command | What it does |
| --- | --- |
| `/cwl stats [clan] [user]` | How we're doing: the group's standings, medals and the result of each round |
| `/cwl stars [clan] [user] [season]` | Each player's stars, triples, destruction and defense in a CWL season |
| `/cwl attacks [clan] [user] [season]` | Who has attacked, who missed and who still has to attack this round |
| `/cwl history [player] [user] [season]` | A player's CWL attacks and defenses, round by round |
| `/cwl lineup [clan] [user] [round]` | Both lineups of a round, with Town Halls and hero levels |
| `/cwl members [clan] [user]` | The clans in our group: Town Halls and every clan's roster |
| `/cwl round [clan] [user] [round]` | One round's war: score, lineups, matchup and attacks |

## Clan Capital

Raid Weekends and Capital Gold

| Command | What it does |
| --- | --- |
| `/capital raids [clan] [weeks_back]` | Raid Weekend summary with each member's attacks and loot |
| `/capital contributions [clan] [season]` | Capital Gold contributed per member this season |
| `/capital history [player] [user]` | A player's Raid Weekends (attacks and loot) |

## Clan Games

Everyone's points

| Command | What it does |
| --- | --- |
| `/clangames [clan] [month] [cap] [show_missing]` | Clan Games points leaderboard |

## Clan and player info

Clan and player profiles, upgrades, activity, donations

| Command | What it does |
| --- | --- |
| `/clan info [clan]` | Clan overview: leagues, war record, requirements, Town Halls |
| `/clan members [clan] [view]` | Member list with a chosen view |
| `/player info [player] [user]` | Player profile, linked user, name history and activity |
| `/clan activity [clan]` | Hourly activity graph over the last 7 days |
| `/clan compo [clan]` | Town Hall composition of a clan |
| `/clan donations [clan] [season]` | Season donation leaderboard for a clan |
| `/clan history [player] [user]` | A player's join/leave history across tracked clans |
| `/clan lastseen [clan]` | When each member was last active (estimated) |
| `/player rushed [player] [user]` | Units below the previous Town Hall's max levels |
| `/player units [player] [user]` | Troop, spell, hero and pet levels compared with the Town Hall's max |
| `/player upgrades [player] [user]` | Remaining upgrades for the current Town Hall |

## Family summaries

All your clans side by side

| Command | What it does |
| --- | --- |
| `/summary activity [season] [clans]` | Most active players this season |
| `/summary best [season] [clans]` | Top performers this season across categories |
| `/summary capital [weekend] [clans]` | Raid Weekend results per clan |
| `/summary clan-games [games] [clans]` | Clan Games points per clan and top scorers |
| `/summary cwl-status [clans]` | CWL league and current status for every clan |
| `/summary donations [season] [clans]` | Season donations per clan and top donors |
| `/summary missed-wars [season] [clans] [war_type]` | Missed war attacks this season, per clan and player |
| `/summary trophies [clans]` | Trophy totals per clan and top players |
| `/summary war-results [season] [clans] [war_type]` | Season war wins/losses per clan |
| `/summary wars [clans]` | Current war status for every clan |

## Armies and Super Troops

What's in an army link, and who has a Super Troop active

| Command | What it does |
| --- | --- |
| `/army link <link> [name]` | Show the troops, spells, heroes and Clan Castle troops in an army link |
| `/boosts [clan]` | Show which clan members have Super Troops boosted |

## Rosters

Signups for CWL and wars, suggested lineups, pings

New to this? The [CWL guide](cwl-guide.md) goes through it step by step.

| Command | What it does |
| --- | --- |
| `/roster create <clan> <name> [category] [max_members] [min_th] [max_th] [min_heroes] [max_accounts_per_user] [allow_unlinked] [allow_multi_signup] [allow_group_selection] [roster_role] [sort_by] [start_time] [end_time] [color] [import_members] [scoring]` | 🔒 Create a roster: a signup list for CWL, a war or an event |
| `/roster post <roster> [channel]` | 🔒 Post a roster with Sign up and Opt out buttons (kept up to date) |
| `/roster suggest <roster> [size] [rotators] [substitutes] [cwl_seasons] [ranked_weeks] [scoring] [apply]` | Suggest a lineup from who signed up, by war history and strength |
| `/roster show <roster>` | Show a roster |
| `/roster ping <roster> [ping_option] [group] [message] [channel]` | 🔒 Ping a roster's players, or clan members who haven't signed up (asks first) |
| `/roster autoping off <roster> [which]` | 🔒 Stop automatic pings for a roster |
| `/roster autoping set <roster> [hours_before_end] [hours_before_start] [message] [channel]` | 🔒 Ping clan members who haven't signed up, before a roster starts or closes |
| `/roster clear <roster>` | 🔒 Remove every signup from a roster (asks first) |
| `/roster clone <roster> <new_name>` | 🔒 Copy a roster's settings and groups (not members) |
| `/roster close <roster>` | 🔒 Close a roster: players can't sign up or opt out by themselves |
| `/roster delete <roster>` | 🔒 Delete a roster and its signups (asks first) |
| `/roster edit <roster> [name] [clan] [category] [max_members] [min_th] [max_th] [min_heroes] [max_accounts_per_user] [allow_unlinked] [allow_multi_signup] [allow_group_selection] [roster_role] [remove_role] [sort_by] [start_time] [end_time] [color] [scoring]` | 🔒 Change a roster's settings (what you leave empty stays as it is) |
| `/roster export <roster>` | Download a roster as CSV |
| `/roster groups create <roster> <name> [managers_only]` | 🔒 Add a group to a roster |
| `/roster groups delete <roster> <group>` | 🔒 Delete a roster group (asks first; its players stay signed up) |
| `/roster groups edit <roster> <group> [new_name] [managers_only]` | 🔒 Rename a roster group or change who can join it |
| `/roster groups list <roster>` | List a roster's groups |
| `/roster list [clan] [category]` | List rosters in this server |
| `/roster manage add <roster> [tags] [user] [group]` | 🔒 Add players to a roster (tags in any format, or a user's accounts) |
| `/roster manage lock <roster> <player>` | 🔒 Keep a signup in its group: suggestions and Apply won't move it |
| `/roster manage move <roster> <tags> [to_roster] [group]` | 🔒 Move players to another roster and/or group |
| `/roster manage passon <roster> [to_roster]` | 🔒 Move players who weren't picked on to the next clan's CWL roster |
| `/roster manage players <roster>` | 🔒 Edit a roster's players as lists: remove, move or add many at once |
| `/roster manage remove <roster> [tags] [user]` | 🔒 Remove players from a roster |
| `/roster manage unlock <roster> <player>` | 🔒 Let suggestions and Apply move a locked signup again |
| `/roster open <roster>` | 🔒 Open a closed roster for signups again |
| `/roster optout <roster> <account>` | Remove one of your accounts from a roster |
| `/roster signup <roster> <account> [group]` | Sign one of your linked accounts up for a roster |

## Bases

Your base library, and a new base for each player in CWL

New to this? The [CWL guide](cwl-guide.md) goes through it step by step.

| Command | What it does |
| --- | --- |
| `/bases panel [clan]` | 🔒 Your base library and each CWL round's bases, with buttons (only you see it) |
| `/bases add <name> <town_hall> [type] [link] [image] [notes] [cc_troops]` | 🔒 Add a base to the library |
| `/bases delete <name>` | 🔒 Delete a base and its usage history |
| `/bases edit <name> [new_name] [town_hall] [type] [link] [image] [notes] [cc_troops]` | 🔒 Edit a base (what you leave empty stays as it is) |
| `/bases list [town_hall] [type] [unused_only] [clan]` | List bases and how often each was used this CWL |
| `/bases post <name> [channel]` | Post a base card with a copy-link button |
| `/bases unuse <name> [war_round] [clan]` | 🔒 Undo the latest usage of a base this CWL |
| `/bases usage [clan] [season]` | Which bases were used in which CWL rounds, and by whom |
| `/bases use <name> [war_round] [player] [clan]` | 🔒 Mark a base as used in this month's CWL |
| `/bases voting <enabled>` | 🔒 Turn vote reactions on base posts on or off |

## Clan requirements

What it takes to join and stay, and who doesn't meet it

New to this? The [Requirements guide](requirements-guide.md) goes through it step by step.

| Command | What it does |
| --- | --- |
| `/requirements setup [clan]` | 🔒 Set what a clan asks of its members, and who is told |
| `/requirements check <players>` | See which of the clans here an account may join |
| `/requirements report [clan] [season]` | 🔒 See who in a clan doesn't meet its rules |

## Bans and strikes

Notes on players, and a warning when one joins

| Command | What it does |
| --- | --- |
| `/flag create <flag_type> <player> [reason] [expiry_days] [weight] [dm]` | 🔒 Record a ban or a strike for a player |
| `/flag delete <flag_id>` | 🔒 Delete a ban or strike |
| `/flag list [flag_type] [player] [clans] [include_expired] [min_strike_weight]` | List active bans and strikes |
| `/flag summary [clans] [min_strike_weight]` | Players' active strike totals, highest first |

## Autoroles and nicknames

Roles and nicknames that follow the game

| Command | What it does |
| --- | --- |
| `/autorole clan-roles <clan> [leader] [co_leader] [elder] [member] [everyone] [only_verified]` | 🔒 Roles for the Leader, Co-Leaders, Elders and Members of a clan |
| `/autorole town-hall <level> [role]` | 🔒 Role for a Town Hall level |
| `/autorole refresh [user] [everyone]` | Update roles and nicknames now: yours, someone's or everyone's |
| `/nickname config [family_format] [non_family_format] [preference] [enabled]` | 🔒 Nickname formats. Variables: {NAME} {TH} {ROLE} {ALIAS} {CLAN} {DISCORD} |
| `/autorole builder-hall <level> [role]` | 🔒 Role for a Builder Hall level |
| `/autorole builder-leagues <league> [role]` | 🔒 Role for a Builder Base league |
| `/autorole config [auto_update] [removal_delay_hours] [allow_not_linked] [allow_non_family] [only_verified]` | 🔒 Change how autoroles are given and removed |
| `/autorole disable <kind> [clan] [role]` | 🔒 Remove autoroles of a type: all, one clan's or one role's |
| `/autorole family [family_role] [exclusive_family_role] [guest_role] [verified_role] [account_linked_role] [family_leaders_role]` | 🔒 Roles for people in this server's clans (family), guests, verified accounts and leaders |
| `/autorole leagues [role] [league] [min_trophies] [max_trophies]` | 🔒 Role for a league, or a Legend trophy band |
| `/autorole list` | Show this server's autoroles and their settings |
| `/autorole wars <clan> [role]` | 🔒 Role for a clan's war lineup while the war runs |
| `/nickname preview [user]` | Preview the nickname a user would get |

## Exports

Spreadsheets of members, wars, CWL and more

| Command | What it does |
| --- | --- |
| `/export members [clans]` | 🔒 Download your clans' current members (CSV) |
| `/export attacks [clans] [season]` | 🔒 Download every war attack your clans made in a season (CSV) |
| `/export capital [clans] [season]` | 🔒 Download who took part in a season's Raid Weekends (CSV) |
| `/export clangames [clans] [games]` | 🔒 Download Clan Games points (CSV) |
| `/export cwl [clans] [season]` | 🔒 Download your clans' attacks in the latest CWL, or the one before (CSV) |
| `/export missed [clans] [season]` | 🔒 Download a season's missed war attacks (CSV) |
| `/export season [clans] [season]` | 🔒 Download a season's donations, Capital Gold and activity per member (CSV) |
| `/export users [clans]` | 🔒 Download Discord users and their linked accounts (CSV) |
| `/export wars [clans] [season]` | 🔒 Download a season's wars with their results (CSV) |

## About, status and privacy

Is everything running? See or delete the data about you

| Command | What it does |
| --- | --- |
| `/about` | About ClashHero, its terms and privacy policy |
| `/help` | Where to start, and every ClashHero command by topic |
| `/privacy delete` | Delete all data linked to your Discord account |
| `/privacy mydata` | See what ClashHero stores that is linked to you |
| `/status` | Whether the Clash of Clans API is up and how fresh ClashHero's data is |


---

This page is generated from the bot's code, so it always matches what the bot can do.
