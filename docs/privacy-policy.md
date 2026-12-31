---
title: ClashHero Privacy Policy
---

# ClashHero Privacy Policy

**Effective date:** December 31, 2026

**What changed:** a server's managers can now set requirements for a clan: rules for joining it, and for its
members. The bot tells the managers who doesn't meet them, and any member can check which of the server's
clans a player may join. For this the bot also keeps how many multiplayer attacks players win each season,
and their single attacks in Raid Weekends. And for suggested roster lineups, it can now look up results of
players who signed up that it didn't record itself: Clan War League results in ClashKing's public archive,
and past ranked leagues and attacks in the game's own API. It also keeps which ranked league players were
in each week.

ClashHero ("the bot", "we", "us") is a Discord bot that helps people run Clash of Clans clans. It is
operated by the ClashHero Team (Alex Hassett). This policy explains what data the bot collects, why, how long it is
kept, and how you can see or delete it. Questions or requests: **[clashherobot@gmail.com](mailto:clashherobot@gmail.com)**.

## Summary

- We collect what the bot's features need. We don't read your messages.
- We never sell or rent data, never use it for advertising, and never share it except as described
  below.
- `/privacy mydata` shows what kind of data is saved with your Discord ID. `/privacy delete` deletes
  that data or takes your ID off it.
- When ClashHero is removed from a server, everything set up there is deleted. Linked accounts and
  alerts sent to your own DMs are yours, not the server's, so they stay (see section 4).
- Game data comes from the official Clash of Clans API, and some Clan War League results from ClashKing's
  public archive. ClashHero never signs in to anyone's game account.

## 1. Data we collect

### From Discord

| Data | Why |
| --- | --- |
| Discord user ID | To remember which Clash of Clans accounts are linked to you, your alerts, roster signups and target calls, roles you are about to lose, and who set up or changed something. The bot also uses it to ping or DM you about your linked accounts, e.g. in reminders or when a manager tells you about a ban or strike. Server managers can link an account to you or sign it up for a roster, and any member can claim a target for it. Posts and lists can name who did something, e.g. who added a flag or a base card or changed a roster |
| Server (guild), channel and role IDs, and the IDs of the bot's own posts | To store each server's settings (tracked clans, log channels, reminders, autoroles and similar) and keep the posts up to date |
| Server member list and members' roles | To give and remove roles, set nicknames, see who may use manager commands and whom a reminder may ping, show names in lists and downloads, and check who is in the server. Discord sends the list when the bot starts, and the bot keeps it in memory while it runs. The only part it stores is which role a member is about to lose |
| What you type into commands | To carry out the command, e.g. player tags, roster names, base names and links, reminder text, target-call notes, flag reasons, push event prizes, notes and reasons, and a clan's requirements |
| Images you attach to `/bases add` or `/bases edit`, or upload in the base library panel's form | We store the image itself, so the bot can show it on the base card and attach it again when the base is posted or sent |

We do **not** collect message content, voice data, or your email address, and we do not store
Discord usernames or avatars.

### From the Clash of Clans API

ClashHero reads **public** game data from Supercell's official Clash of Clans API for the clans that
servers add, the players linked to or tracked by the bot, and their opponents in wars and ranked
battles. It also reads any other player or clan that someone looks up with a command, but doesn't save
that data. What it reads includes player tags and names, Town Hall, hero, troop, spell and equipment
levels, trophies and league, donations, war and Clan War League attacks, Clan Capital raids, Clan Games
progress, clan membership and clan settings, achievement progress, and recent ranked battles from
players' public battle logs (opponent name and tag, stars, destruction and the army used).

To show ranks and countries, the bot also reads the game's **public leaderboards**: the top 200 of the
world and of each country, and the final Legend League I ranking of each season. Once a day, just before
the daily reset, it reads the trophies of the Legend League I players it knows, to rank them. These
leaderboards include players whom nobody linked and no server tracks. For those the bot keeps the player
tag, country, league, ranks and trophies. It only has their name if it knows them from a battle or a
clan it tracks.

The bot also reads which ranked league players were in during past weeks: those who signed up for a roster,
the members of clans with a rule about leagues, and whoever is checked against such a rule. For those who
signed up for a roster, it also reads the attacks of their last two ranked tournaments: the day, stars and
destruction of each.

When somebody asks for a suggested roster lineup, the bot looks up finished Clan War League seasons that
players who signed up fought in clans it didn't follow at the time. These results come from
[ClashKing](https://clashk.ing), a public archive of Clash of Clans wars: the clan they played for, its
league, and the stars, destruction and Town Hall of each of their attacks.

From this public data the bot also **works out** some information, for example:

- estimated "last seen" times and activity counts, based on changes between checks;
- trophies won or lost per ranked battle, from the stars and destruction in the battle log or, without
  one, from the change in trophies between checks;
- each Legend League I player's rank at the end of a day;
- player name history and clan join/leave history;
- Clan War League stars won each season, from the change in the "War League Legend" achievement;
- multiplayer attacks won each season, from the change in the "Conqueror" achievement;
- how close a player's heroes are to their max level, and how rushed an account is;
- roster suggestion scores, worked out when someone asks for a suggested lineup and not stored;
- who meets the requirements that a server's managers set for a clan, worked out each time (what is
  stored is listed below);
- war, raid and season statistics.

These are estimates and may be inaccurate.

### CWL bases

For servers that turn on CWL bases for a clan, the bot stores:

| Data | Why |
| --- | --- |
| For each round, the lineup players' tags, names and Town Halls, the base each one was given and why, and its status (sent, set, kept or taken out of the lineup) | To hand out each player a layout they have not used, to swap it after a 3-star, and to follow changes to the lineup until the round starts |
| When each base was sent, set and reminded about, and how it was delivered (DM or channel) | To send reminders once, show who has set their base, and fall back to the channel when a DM fails |
| Each clan's settings (delivery, channel, swap and reminder options) and the Discord user ID of whoever last changed them, with the time | To run the feature the way the server's managers set it up, and to show who changed it last |
| Usage history: which player used which base in which round, for which clan | To avoid repeating layouts within a CWL season. Marking a base as used with `/bases use` is stored in any server |
| Stars conceded on each used base | Read from the war attacks the bot already keeps, and shown in `/bases usage`. If a clan only swaps 3-starred bases, the bot also marks which ones were |

Players are identified by their Clash of Clans tags, not by Discord account. The bot may send a base in
a DM or post it in the clan's channel, where it pings the linked player if they're in the server.

### Push events

For servers that set up a push event (prizes for a clan's best season finishes), the bot stores:

| Data | Why |
| --- | --- |
| The event's clan, season, prizes, rules, note and channels, and the messages it posted | To run the event the way the server's managers set it up, and to keep its posts up to date |
| The tags and names of the players in it | To show their standings and work out who won what |
| The managers' decision to count or skip a player, and the reason if they gave one | To follow it. The standings everyone can see say that leaders counted or skipped a player, but not who decided or why |
| The winners as posted and as sent to the managers, with their places, prizes, ranks and trophies | To tell the managers what has changed since |
| The Discord user ID of whoever set up or last changed the event, added a player or decided about one, with the time | To show in the managers' results who decided about a player. The others are stored but not shown |

- Everything else in the results, such as days in the clan and missed CWL attacks, is worked out from
  the game data above and not stored.
- The managers see the results privately and in the channel they chose for them. Everyone who can read
  that channel sees them too.
- The results also show why a player was counted or skipped, which Discord account a winner has linked
  (only if that person is in the server), and missed CWL attacks on the other accounts linked to it.
- ClashHero never pays anyone and doesn't ask for payment details.

### Clan requirements

For servers that set requirements for a clan (rules for joining it, and for its members), the bot stores:

| Data | Why |
| --- | --- |
| The clan's requirements, the managers' channel and what is posted there, and the last season it got a report on | To check the clan the way the server's managers set it up, and to post each report only once |
| The tags of players the managers excused, from which rules, and until when | To leave them out of the check |
| The tags of players the managers were told about, for which rule, and when | To tell them only once |
| The Discord user ID of whoever last changed the requirements or excused a player, with the time | To show the managers who changed the requirements last. Who excused a player is stored but not shown |

- Who meets the requirements is worked out each time, from the game data above and the server's own bans
  and strikes. Apart from whom the managers were told about, the result isn't stored.
- The managers see the result privately and in the channel they chose for it. Everyone who can read that
  channel sees it too.
- Any member can check which of the server's clans a player may join, and what is missing for the others.
  Managers also see there the player's bans and strikes in the server, earlier stays in its clans, missed
  war attacks, and how a member stands with their clan's requirements. If there is a ban or too many
  strikes, everyone else is told to ask a leader first.
- Managers can post a report, or what the check says about a player, for everyone. Such a post leaves out
  bans, strikes and who is excused. So do the posts in the managers' channel if everyone in the server can
  read it.
- The bot only knows what it recorded, so a result can be incomplete or wrong.
- ClashHero can't remove anyone from a clan. What happens next is up to the clan's leaders.

### Account verification

When you use `/verify`, you give the bot a one-time API token from the game's settings. The bot
sends it to Supercell to confirm you own the account, and then discards it. It is never stored.

### Technical log and backups

The bot's technical log can hold Discord IDs, player and clan tags, and parts of a command that failed.
We only use it to find faults. It has a fixed size, so new entries replace the oldest ones.

Copies of the database are kept by the company that hosts our server and on the operator's own
computer, to restore it after a fault. On the operator's computer, we delete copies older than 30 days
each time we make a new one. If we delete your data, an older copy can still hold it until that copy is
deleted.

### This website

The website is hosted by GitHub and loads its fonts from Google. Both receive your internet address when
you open a page. We don't collect anything about visitors.

## 2. How we use data

Only to provide ClashHero's features: tracking and statistics, logs, boards and live messages,
reminders and alerts, rosters, target calls, flags (bans and strikes), base tracking, push events, clan
requirements, autoroles and nicknames, account linking, downloads, and keeping the bot secure and working.
We may look at totals, such as the number of servers.

## 3. Who can see it

- **Members of any server that has the bot** can see what the bot posts there, e.g. stats, logs,
  rosters and push event standings. They can also read the server's flags, check which of its clans a
  player may join, list which players of its clans are linked to whom, and download its rosters, with
  Discord IDs and names. A server can add any clan, set requirements for it, and flag or check any player,
  so this can include your game accounts even if you aren't in that server. But its lists and downloads
  name the Discord user linked to an account only if that person is in the server.
- **Server managers** can also see and manage server data such as flags, rosters, reminders, push event
  results and clan requirements, and see who doesn't meet these. They can download a list of the server's
  members who are linked to its clans' players, with their Discord IDs, their names and all their linked
  accounts.
- **Anyone who uses the bot** can look up the game data it has on a player, and which Discord and Clash
  of Clans accounts are linked to each other, for example with `/player info`, `/whois` or `/profile`.
  They can also follow any player to get alerts about their ranked battles (`/track add`).
- **Service providers** that host and run the bot, only as needed to operate it.
- **Supercell** receives the requests the bot makes to the Clash of Clans API, such as player tags,
  and verification tokens you provide.
- **ClashKing** receives the player tags of those signups, and the tags of the clans they played for. It
  gets nothing from Discord: no names, no IDs and not which server asked.
- **flagcdn.com** provides country flag pictures. It only learns which flag was needed.
- **Discord** processes everything sent through its platform under
  [Discord's Privacy Policy](https://discord.com/privacy).
- **Legal requirements.** We may disclose data if required by law or to protect the bot, its users
  or others from harm or abuse.

We never sell, rent or trade data.

## 4. How long we keep it

| Data | Kept for |
| --- | --- |
| Linked accounts | Until you or a manager of a server you're in removes the link, someone else verifies the account as theirs, or you delete your data |
| Alerts sent to your DMs | Until you remove them or delete your data |
| Alerts posted in a server's channels, roster signups | Until you or the server's managers remove them, you delete your data, or the bot is removed from the server |
| Target calls (who claimed which base, and the note) | About 13 months, or until you or a manager clears them while the war is on, you delete your data, or the bot is removed from the server |
| Roles waiting to be removed | Until the bot removes the role, at most 90 days after the planned date |
| Server settings and server-created content (rosters, flags, reminders, bases) | Until the server's managers delete it or the bot is removed from the server. This includes expired flags |
| Settings of CWL bases for a clan | Until the bot is removed from the server (turning the feature off keeps them, so it can be turned back on as it was) |
| Bases handed out in each CWL round, and base usage history | About 13 months, or until the bot is removed from the server |
| Base images | Until the base is deleted or the bot is removed from the server |
| Push events, with their players, decisions and posted winners | About 13 months, or until the server's managers delete them or the bot is removed from the server |
| A clan's requirements, and who is excused from them | Until the server's managers delete them or the bot is removed from the server (taking the clan off the server keeps them, in case it's added again). If a player is only excused from the rules for joining: 60 days after they left the clan. If only for a season: 60 days after it ended |
| Which players a clan's managers were told about because of its requirements | 60 days, or until the server's managers delete the requirements or the bot is removed from the server |
| Hourly activity estimates | 90 days |
| War, raid, legend, Clan Games, season, CWL star, attack win and membership history, ranked leagues by week, and looked-up Clan War League and ranked results | About 13 months |
| Single attacks in Raid Weekends (who attacked which district, and the destruction) | 70 days |
| The game's top 200 at the end of each day | About 13 months |
| ClashHero's daily Legend League I ranking | 62 days |
| The game's leaderboards as last read | Until the next read replaces them. If the game stops publishing a country's leaderboard, the last one is deleted after about 30 days |
| Countries and final season rankings from the game's leaderboards | No end date. If you ask us, we delete them, but the bot saves them again if the player appears in one of the game's leaderboards again |
| Other saved data on players (name, earlier names, levels, "last seen" and similar) | 180 days after the bot last read them. For linked accounts, as long as they are linked |

When ClashHero is removed from a server, everything set up in that server is deleted right away or, if
the bot was offline at that moment, as soon as it starts again. The one exception: if the bot finds
itself missing from most of its servers at once, which points to a technical problem rather than real
removals, it waits about a week before deleting, in case it comes back. Game data about the server's
clans is deleted later, as the table says; only a clan's own details, such as its name, level and
leagues, stay.

Linked accounts and alerts sent to your DMs are kept either way, and the bot goes on reading those
players' game data. If you can't use its commands any more, email us to have them removed.

## 5. Your choices and rights

- **See your data:** `/privacy mydata` shows your linked accounts and how many records of each kind have
  your Discord ID. For a full copy, email us.
- **Delete your data:** `/privacy delete` removes your linked accounts, alerts, roster signups and
  target calls in every server.
  - Things you set up for a server (such as reminders, flags and bases) stay, without your Discord ID.
  - What is stored about your Clash of Clans accounts also stays: game history, flags, base layouts,
    places in push events, what is kept about them for a clan's requirements, and roster signups or target
    calls entered before the account was linked to you. It is deleted as section 4 says.
  - Messages the bot already posted stay in Discord.
  - If a server removes roles with a delay, the bot notes your Discord ID until it has removed them
    (see section 4).
- **Remove specific things:** `/link delete` unlinks an account, `/track remove` stops alerts you set
  up, and `/caller clear` takes back a target call while the war is on. While signups are open, you can
  leave a roster with its Opt out button; after that, ask a roster manager.
- **Other requests**, such as correcting data or removing game history about a player tag you own:
  email **[clashherobot@gmail.com](mailto:clashherobot@gmail.com)**. We respond within 30 days. If the
  bot reads the player again, it saves new data about them.

Depending on where you live (for example the EU, UK or California), you may have additional rights,
such as to access, correct, delete or move your data, or to object to processing. Contact us to use
them. Where the GDPR applies, we process data on the basis of our legitimate interest in providing
the features you and your server choose to use, and on your consent where you link or verify an
account yourself.

## 6. Security

Data is stored on a server we rent from a hosting company and protected with reasonable technical
measures. No system is perfectly secure, so we can't guarantee absolute security. If a breach affects
your data, we will notify affected users as required by law.

## 7. Children

You must meet Discord's minimum age requirement (at least 13, or older where local law requires) to
use ClashHero. We don't knowingly collect data from children below that age; if you believe we have,
contact us and we will delete it.

## 8. International users

ClashHero may store and process data in the United States or other countries where our service
providers operate.

## 9. Changes

We may update this policy. We'll change the effective date above and, for significant changes, post
a notice through the bot or on this website. Continuing to use ClashHero after a change means you
accept the updated policy.

## 10. Contact

ClashHero Team (Alex Hassett): [clashherobot@gmail.com](mailto:clashherobot@gmail.com)

---

ClashHero is not affiliated with Discord. This material is unofficial and is not endorsed by
Supercell. For more information see Supercell's Fan Content Policy:
[www.supercell.com/fan-content-policy](https://www.supercell.com/fan-content-policy).
