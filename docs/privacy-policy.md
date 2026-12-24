---
title: ClashHero Privacy Policy
---

# ClashHero Privacy Policy

**Effective date:** December 24, 2026

ClashHero ("the bot", "we", "us") is a Discord bot that helps people run Clash of Clans clans. It is
operated by the ClashHero Team (Alex Hassett). This policy explains what data the bot collects, why, how long it is
kept, and how you can see or delete it. Questions or requests: **[clashherobot@gmail.com](mailto:clashherobot@gmail.com)**.

## Summary

- We only collect what the bot's features need. We don't read your messages.
- We never sell or rent data, never use it for advertising, and never share it except as described
  below.
- You can see your data with `/privacy mydata` and delete it with `/privacy delete` at any time.
- When ClashHero is removed from a server, that server's data is deleted. Alerts sent to your own
  DMs are yours, so they stay until you remove them.
- ClashHero only uses the official Clash of Clans API. It never signs in to anyone's game account.

## 1. Data we collect

### From Discord

| Data | Why |
| --- | --- |
| Discord user ID | To remember which Clash of Clans accounts you linked, your alerts, roster signups and target calls |
| Server (guild), channel and role IDs | To store each server's settings: tracked clans, log channels, reminders, autoroles and similar |
| Server member list and members' roles | To give and remove roles, set nicknames, and check who is in the server before sending them something. Discord sends the list when the bot starts. It is kept in memory while the bot runs and not stored, apart from roles waiting to be removed |
| What you type into commands | To carry out the command, e.g. player tags, roster names, base names and links, reminder text, target-call notes, flag reasons, and push event prizes, notes and reasons |
| Images you attach to `/bases add` or upload in the base library panel's form | We store the image file itself (and its file name), not only the Discord link, so the bot can show it on the base card and attach it again when the base is posted or sent |

We do **not** collect message content, voice data, or your email address, and we do not store
Discord usernames or avatars.

### From the Clash of Clans API

ClashHero reads **public** game data from Supercell's official Clash of Clans API for the clans that
servers add and the players linked to or tracked by the bot. This includes player tags and names,
Town Hall and hero levels, trophies and league, donations, war and Clan War League attacks, Clan
Capital raids, Clan Games progress, clan membership and clan settings, troop, spell, hero and
equipment levels, achievement progress, and recent ranked battles from players' public battle logs
(opponent name and tag, stars, destruction and the army used).

To show ranks and countries, the bot also reads the game's **public leaderboards**: the top 200 of the
world and of each country, and the final Legend League I ranking of each season. Once a day, just before
the daily reset, it reads the trophies of the Legend League I players it knows, to rank them. These
leaderboards include players whom nobody linked and no server tracks. For those the bot keeps the player
tag, country, ranks and trophies, but no name.

From this public data the bot also **works out** some information, for example:

- estimated "last seen" times and activity counts, based on changes between checks;
- trophies won or lost per ranked battle, from the stars and destruction in the battle log or, without
  one, from the change in trophies between checks;
- each Legend League I player's rank at the end of a day;
- player name history and clan join/leave history;
- Clan War League stars won each season, from the change in the "War League Legend" achievement;
- how close a player's heroes are to their max level, and how rushed an account is;
- roster suggestion scores, worked out when someone asks for a suggested lineup and not stored;
- war, raid and season statistics.

These are estimates and may be inaccurate.

### CWL base layouts

For servers that turn on CWL base layouts for a clan, the bot stores:

| Data | Why |
| --- | --- |
| For each round, the lineup players' tags and names, the base each one was given and why, and its status (sent, set or kept) | To hand out each player a layout they have not used, and to swap it after a 3-star |
| When each base was sent, set and reminded about, and how it was delivered (DM or channel) | To send reminders once, show who has set their base, and fall back to the channel when a DM fails |
| Each clan's settings (delivery, channel, swap and reminder options) and the Discord user ID of whoever last changed them, with the time | To run the feature the way the server's managers set it up, and to show who changed it last |
| Usage history: which player used which base in which round, for which clan | To avoid repeating layouts within a CWL season |
| Stars conceded on each used base | Not stored separately: it is read from the public war attacks the bot already keeps (see above) and shown in `/bases usage` |

Players are identified by their Clash of Clans tags, not by Discord account. The bot may send a base to
a linked player in a Discord DM.

### Push events

For servers that set up a push event (prizes for a clan's best season finishes), the bot stores:

| Data | Why |
| --- | --- |
| The event's clan, season, prizes, rules, note and channels, and the messages it posted | To run the event the way the server's managers set it up, and to keep its posts up to date |
| The tags and names of the players in it | To show their standings and work out who won what |
| The managers' decision to count or skip a player, and the reason if they gave one | To follow it. The standings everyone can see say that leaders counted or skipped a player, but not who decided or why |
| The winners as last posted and as last sent to the managers, with their places, prizes, ranks and trophies | To tell the managers what has changed since |
| The Discord user ID of whoever set up or last changed the event, added a player or decided about one, with the time | To show in the managers' results who decided |

Apart from those winners, places, days in the clan and missed CWL attacks are worked out from the game
data above and not stored. The managers see the results privately and in the channel they chose for them, where everyone
who can read that channel sees them too. The results also show who decided about a player and why,
which Discord account a winner has linked, and missed CWL attacks on the other accounts linked to it.
ClashHero never pays anyone and doesn't ask for payment details.

### Account verification

When you use `/verify`, you give the bot a one-time API token from the game's settings. The bot
sends it to Supercell to confirm you own the account, and then discards it. It is never stored.

### Technical log and backups

The bot's technical log can hold Discord IDs and player tags. We only use it to find faults, and new
entries overwrite the oldest ones. We also save copies of the database, to be able to restore it after a
fault. Data that was deleted since then can still be in such a copy until the copy is deleted.

### This website

The website is hosted by GitHub and loads its fonts from Google. Both receive your internet address when
you open a page. We don't collect anything about visitors.

## 2. How we use data

Only to provide ClashHero's features: tracking and statistics, logs and live messages, reminders and
alerts, rosters, base tracking, push events, autoroles and nicknames, account linking, and keeping the
bot secure and working. We may look at aggregated, non-identifying usage information (such as the
number of servers) to keep the bot running well.

## 3. Who can see it

- **Members of the servers you use the bot in.** Information the bot posts in a server can be seen
  by that server's members, e.g. stats, logs, rosters and push event standings. Every member can also
  read the server's flags. Server managers can see and manage server data such as flags, rosters,
  reminders and push event results.
- **Anyone who uses the bot.** Which Discord account a Clash of Clans account is linked to can be looked
  up in any server that has ClashHero, with `/whois` or `/profile`.
- **Service providers** that host and run the bot, only as needed to operate it.
- **Supercell** receives the requests the bot makes to the Clash of Clans API, such as player tags,
  and verification tokens you provide.
- **Discord** processes everything sent through its platform under
  [Discord's Privacy Policy](https://discord.com/privacy).
- **Legal requirements.** We may disclose data if required by law or to protect the bot, its users
  or others from harm or abuse.

We never sell, rent or trade data.

## 4. How long we keep it

| Data | Kept for |
| --- | --- |
| Linked accounts and alerts sent to your DMs | Until you delete them or delete your data |
| Alerts posted in a server's channels, roster signups | Until you delete them, delete your data, or the server removes the bot |
| Server settings and server-created content (rosters, flags, reminders, bases) | Until the server's managers delete it or the bot is removed from the server |
| CWL base layout settings for a clan | Until the bot is removed from the server (turning the feature off keeps them, so it can be turned back on as it was) |
| CWL base layouts handed out each round, and base usage history | About 13 months, or until the bot is removed from the server |
| Base images | Until the base is deleted or the bot is removed from the server |
| Push events, with their players, decisions and posted winners | About 13 months, or until the server's managers delete them or the bot is removed from the server |
| Hourly activity estimates | 90 days |
| War, raid, legend, Clan Games, season, CWL star and membership history | About 13 months |
| The game's top 200 at the end of each day | About 13 months |
| ClashHero's daily Legend League I ranking | 62 days |
| The game's leaderboards as last read | Until the next read replaces them |
| Countries and final season rankings from the game's leaderboards | Until you ask us to remove them |
| Other cached data on players (name, levels, "last seen" and similar) | 180 days after the bot last read them. For linked accounts, as long as they are linked |

When ClashHero is removed from a server, that server's data is deleted right away. If the bot was
offline when it was removed, the data is deleted as soon as it starts again. The one exception: if
the bot finds itself missing from most of its servers at once, which points to a technical problem
rather than real removals, it waits up to 7 days before deleting. Alerts sent to your DMs are kept
either way; `/track remove` stops them.

## 5. Your choices and rights

- **See your data:** `/privacy mydata`.
- **Delete your data:** `/privacy delete` removes everything linked to your Discord account in every
  server. Server settings you created (such as reminders) belong to that server, so they are kept
  but no longer attributed to you (this includes the "last changed by" on CWL base layout settings,
  and who set up a push event or decided about a player in it). CWL base layouts handed out to players
  and the players in push events are tied to Clash of Clans tags rather than your Discord account, so
  they are not removed this way; they expire as described above.
- **Remove specific things:** `/link delete` unlinks an account; `/track remove` stops alerts;
  roster sign-ups can be withdrawn with the Opt-out button.
- **Other requests**, such as correcting data or removing game history about a player tag you own:
  email **[clashherobot@gmail.com](mailto:clashherobot@gmail.com)**. We respond within 30 days.

Depending on where you live (for example the EU, UK or California), you may have additional rights,
such as to access, correct, delete or move your data, or to object to processing. Contact us to use
them. Where the GDPR applies, we process data on the basis of our legitimate interest in providing
the features you and your server choose to use, and on your consent where you link or verify an
account.

## 6. Security

Data is stored on servers we control and protected with reasonable technical measures. No system is
perfectly secure, so we can't guarantee absolute security. If a breach affects your data, we will
notify affected users as required by law.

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
