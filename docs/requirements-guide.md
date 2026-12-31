---
title: Requirements guide
description: "Set what it takes to join your clan and to stay in it: check who wants to join, and see who doesn't keep to the rules."
---

# Requirements guide

Most clans ask something of their members: a Town Hall to get in, some wars each season, no missed attacks.
You tell ClashHero your clan's rules, and it keeps count: who got in without meeting them, who missed too many
attacks, who did too little this season. It never warns or kicks anybody. What happens next is up to you.

## The short version

1. Run `/requirements setup` and fill in the rules your clan has. Every one of them is optional.
2. On the same page, pick a leaders' channel. The bot then [tells you there](#what-the-bot-posts-by-itself)
   about new members below your rules, and about anybody who reaches a limit, like too many missed attacks.
3. When somebody asks to join, copy the tag from their profile and run
   [`/requirements check`](#when-somebody-wants-to-join).
4. Run [`/requirements report`](#the-report) whenever you want to see who stands out.

> **Who can do what?** Setup and report are for leaders: they take **Manage Server** or the bot manager role,
> which you set with `/config roles`. `/requirements check` is for everybody, so players can look up which of
> your clans they can join before they ask. Your members can't open the setup page, so tell them the rules
> yourself.

## Set the rules

```text
/requirements setup clan:Ravens
```

Pick the clan from the list that comes up while you type. The page shows the clan's rules, and only you see it.
The six buttons with a picture each open a form for one kind of rule. Leave a box empty, and there's no such
rule. You can come back and change everything at any time.

When you save a form, the page says how many members stand out right now. For a rule like missed attacks, it
also says how many it would have hit last season, if the bot already knew your clan then. So you notice when a
rule is too strict.

The numbers come in three kinds:

| The box says | What to type |
| --- | --- |
| **at least**, or **each season** | What a member has to reach, like `4` wars |
| **too many** | The first number that's too many. With `4` missed war attacks, 3 are still fine and the 4th isn't. Type `1` for "not even one". |
| **allowed** | How much is still fine. `0` means none. |

**A season is the game's own:** the 28 days between two resets of Legend League, from Monday to Monday. What
happened in it before you set a rule counts, too. The next season starts from zero, but strikes stay until they
expire.

### To join

What an account needs to get into the clan. Only **new members** are held to it, in their first four weeks,
unless you tick a rule for everybody.

| Box | How it's counted |
| --- | --- |
| **Lowest Town Hall** | Their Town Hall now |
| **Lowest ranked league** | The best league they were in during the last four weeks, so one bad week doesn't matter |
| **Rushed hero levels allowed** | How many levels their heroes are below the maximum of the previous Town Hall, all heroes together. At Town Hall 17, that's the maximum of 16. |
| **Which ones must every member keep to?** | Tick what older members need as well |

### War

| Box | How it's counted |
| --- | --- |
| **Wars each season, at least** | Regular wars in which they attacked. CWL doesn't count. |
| **How many missed war attacks are too many?** | Attacks they had left when a war ended |
| **Three-star rate in %, at least** | In the season's wars and CWL together. Nobody is judged on fewer than 5 attacks. Attacks on bases that already had three stars don't count. |
| **Which attacks count for the rate?** | Those on the same Town Hall, on the same or a higher one, or all of them |
| **How many loot hits are too many?** | Attacks on a base that already had three stars, while a base of their Town Hall or lower was still open |

### CWL

| Box | How it's counted |
| --- | --- |
| **How many missed CWL attacks are too many?** | In one CWL |
| **How many repeated bases are too many?** | Attacks on a base where a clanmate already had stars |
| **Wars before a first CWL** | Regular wars with them in the lineup, in any of your clans. Whoever has fewer is listed as not ready for CWL yet. |

### Raids and Clan Games

| Box | How it's counted |
| --- | --- |
| **Points in each Clan Games, at least** | In the Clan Games that begin in the season |
| **Raid Weekends each season, at least** | Weekends in which they attacked. A season has 4. |
| **Attacks that make a Raid Weekend count** | From 1 to 6. One is enough if you leave it empty. |
| **How many unfinished districts are too many?** | Districts they left for somebody else to finish while they attacked another one |

### Activity

| Box | How it's counted |
| --- | --- |
| **Multiplayer attacks won each season** | Regular and ranked battles together. Wars don't count. |
| **Donations each season** | Troops, spells and Siege Machines, as the game counts them |
| **Activity points each season** | One point for each sign of life the bot sees, like a donation, an attack or an upgrade. Other bots count in their own way, so start low and see what your members reach. |
| **How many days without activity are too many?** | Days since their last sign of life |

### Strikes and exceptions

The game doesn't tell bots everything. Whether somebody attacked with a hero missing, or took a base that was
reserved, is something only you can see. Give them a strike with `/flag create`, set here **how many strikes
are too many**, and the report counts them for you. The same command notes a ban, for a player you don't want
back: the check and the report then say so.

Under **Accounts to leave out**, list the accounts that no rule is for, like fillers and minis. One per line:
a tag, or a member's name.

### Several clans

Set up one clan, then open the next one's page and press **Copy from another clan**. It takes over all the
rules, and the leaders' channel if this clan has none yet. Then you only change what's different. The accounts
to leave out aren't copied.

## When somebody wants to join

The game doesn't tell bots who asked to join. So open the player's profile from the request, copy their tag and
paste it:

```text
/requirements check players:#2PP0JCCL
```

<figure class="post">
<div class="post-card">
<p class="post-title">Alice (#2PP0JCCL)</p>
<p>Town Hall <b>17</b> · <b>Legend League III</b> · <b>4</b> rushed hero levels</p>
<p>⚠️ <b>1</b> strike<br>Was in <b>Ravens</b> until November 15, 2026</p>
<p>✅ May join: <b>Crows</b> (<b>9</b> free places), <b>Owls</b> (<b>6</b> free places)<br>
❌ <b>Ravens</b>: Town Hall <b>17</b>, needs <b>18</b> · <b>4</b> rushed hero levels, none allowed</p>
<p><small>Checked with the game just now.</small></p>
</div>
<figcaption>What a leader sees. Other players don't see strikes, bans, or when somebody was in one of your
clans. If somebody is banned or has too many strikes, others only read that they should ask a leader.</figcaption>
</figure>

- You can paste up to 25 tags or profile links at once, and pick one of them to see it in full.
- For somebody who's already in your clan, leaders also see how they stand with every rule.
- Only you see the answer. Leaders can press **Post for everyone here** to show it to the channel. Strikes and
  earlier stays are left out then, and so is anybody who's banned or has too many strikes.

If somebody gets in without meeting the rules and stays, the leaders' channel gets a note about half an hour
later.

## The report

```text
/requirements report clan:Ravens
```

Without `clan`, you get a line for each of your clans that has rules, with how many members are listed for what.
Pick a clan in the menu below it to see the names. With `season`, you can look at last season instead of this one.
Only you see the report.

<figure class="post">
<div class="post-card">
<p class="post-title">Requirements</p>
<p>Season Dec 28 – Jan 25, 2027 · day 17 of 28</p>
<p><b>New, below the rules to join (1)</b><br><small>Needed: Town Hall <b>17</b></small><br>
<b>Alice</b> · Town Hall <b>16</b><br><small>joined 2 days ago · came from <b>Crows</b></small></p>
<p><b>Reached a limit (2)</b><br><small>Too many: 4 missed war attacks, 1 missed CWL attack</small><br>
<b>Bob</b> · <b>4</b> missed war attacks<br><b>Cara</b> · <b>1</b> missed CWL attack</p>
<p><b>Not ready for CWL yet (1)</b><br><b>Dan</b> · <b>0</b> of 1 war before a first CWL</p>
<p><b>So far this season</b><br>Wars they attacked in: <b>3</b> of 6 members reached 4</p>
<p><b>Below the rules to join, but here for longer (2)</b><br>
<small>Needed: Town Hall <b>17</b>, <b>Legend League III</b></small><br>
Eve (Town Hall <b>16</b>), Finn (<b>Electro League 33</b>)</p>
<p><b>Excused</b><br>Gus (from all rules)</p>
</div>
<figcaption>A report in the middle of a season, with made-up players.</figcaption>
</figure>

| Part | Who stands there |
| --- | --- |
| **New, below the rules to join** | Whoever joined in the last four weeks and doesn't meet them |
| **Below the rules for every member** | Older members below a rule to join that you ticked for everybody |
| **Reached a limit** | Whoever has too many missed attacks, loot hits, strikes and so on. Banned members stand here too. |
| **Not ready for CWL yet** | Whoever needs more wars before their first CWL |
| **So far this season** | How many members have reached each number, from the middle of the season on |
| **Below the rules to join, but here for longer** | Older members who wouldn't get in today. It's for you to know, and not held against them. |
| **Can't tell** | Whatever the bot doesn't know, and why. Nobody is blamed for it. |

During a season, nobody is listed for having too little of something while there's still time. The button
**Who's not there yet** shows them. Once the season is over, there's a list for each rule instead, like
"Wars they attacked in: fewer than 4".

**Post for everyone here** shows the report to the channel. It leaves out what isn't for everyone, like
strikes, bans, excuses, and older members below the rules to join, and it tells you so.

### What the bot doesn't hold against anybody

- **Wars they weren't picked for.** Somebody who's ready for war but wasn't in enough lineups stands under
  "Can't tell". Whoever opted out of war is listed, with a note.
- **Attacks in a war that ended after they left the clan.** If only those make it too many, they stand under
  "Can't tell" as well.
- **Loot hits when no other base was free.** A base they'd attacked before, or that a clanmate was just
  attacking, doesn't count as open.
- **Things they had no time for.** Whoever joined after the first week of a season isn't listed for doing too
  little.
- **Anything it didn't see.** It counts from the day you linked the clan, and the report says so.
- **Rules to join, once somebody is promoted.** New members who are already Elder or higher are only named in
  small print, and the leaders' channel gets no note about them.

If somebody plays for several of your clans, everything counts together, except what they did wrong in another
clan before they joined this one. And whoever leaves and comes back within four weeks isn't a new member.

### Excuse somebody

Is there a good reason? Press **Excuse somebody** under the report, pick the player, and choose what should happen:

| Choice | What it does |
| --- | --- |
| **They're fine with us** | The rules to join don't count for them as long as they stay |
| **Leave them out this season** | No rule counts for them until the season ends |
| **Leave them out for good** | No rule counts for them any more |

To take it back, choose **Count the rules for them again** in the same place.

## What the bot posts by itself

Once you've picked a leaders' channel or thread on the setup page, the bot posts three things there:

| Switch | What comes |
| --- | --- |
| **New members** | Somebody joined and is below the rules to join, banned, or has too many strikes |
| **Reached limits** | Somebody reached a limit. Each player comes up once per rule and season. |
| **Season report** | The whole report, once everything that your rules count is over, like the season's last wars or Clan Games. The setup page says when. |

Nothing is posted until 10 minutes after your last change, so you can finish first. You can turn each of the
three off with its button. If everybody can read the channel, the posts leave out what **Post for everyone
here** leaves out, like strikes and bans. The setup page says so. A channel that a role opens counts as
closed, even if all members have that role: pick one that only leaders can read.

## If something looks wrong

| What you see | What to do |
| --- | --- |
| "Loading options failed" or "This command is outdated" | The bot was updated while your Discord was open. Press Ctrl+R (Cmd+R on a Mac), or close the app on your phone and open it again. |
| Somebody stands under "Can't tell" | The line says why: they're too new, had too few wars, or the bot wasn't there yet. |
| "past weeks not known yet" beside a league | The bot is still asking the game which leagues they were in. Open the report again in a few minutes. |
| This season's numbers are low | The bot counts from the day you linked the clan. The top of the report says since when. |
| Older members don't show up as new | Only somebody who joined in the last four weeks is new. The others are further down, under "here for longer". |
| Somebody couldn't attack for a good reason | The bot only counts. [Excuse them](#excuse-somebody), or leave it at that. |
| Nothing is posted | Look at the setup page: it says if there's no channel yet, a permission is missing, or the bot still waits for you to finish. |

Every command with its options is on the [commands page](commands.md#clan-requirements).
