---
title: CWL guide
description: "Run Clan War League with ClashHero, step by step: signups, lineups with rotators and substitutes, reminders, and bases for every round."
---

# CWL guide

Players sign up with a button, the bot suggests a lineup, you check it, and during the week the bot
keeps track of every round. You have the last word on everything, and the bot only ever picks from
players who are signed up.

## The short version

1. [Create a roster](#create-the-roster) with `/roster create`, then press **Post**.
2. Players press **Sign up** and say whether they can play all 7 days or only step in.
3. [Get a lineup](#get-a-suggestion) with `/roster suggest`, then press **Apply lineup**.
4. [Set it in the game](#set-it-in-the-game). The bot can't do that part.
5. Switch on the [posts and reminders](#posts-and-reminders) with `/logs panel` and
   `/reminders create`.
6. During the week, look at `/cwl stats` and `/cwl attacks`.

> **Who can do what?** Players only need the buttons on the roster's post. 🔒 marks what leaders do:
> it takes **Manage Server** or the bot manager role. For everything about rosters, the roster manager
> role is enough. `/config roles` sets both.

## 1. Collect signups

### Create the roster

🔒 A roster is the signup list for one clan and one CWL.

```text
/roster create clan:Ravens name:January CWL end_time:2027-01-01 06:00
```

Press **Post** under the answer and pick a channel or thread. You can also do that later, with
`/roster post`. The post keeps itself up to date, and **Refresh** updates it right away.

You only need a clan and a name. Everything else is optional:

| Option | What it does |
| --- | --- |
| `category` | What the roster is for. It's CWL unless you pick a war, esports or a trophy push. |
| `end_time` | When signups close, in UTC. Everybody sees it in their own time zone, and the roster closes by itself. |
| `min_th`, `max_th`, `min_heroes` | Who can sign up, by Town Hall and hero levels. |
| `max_members` | How many can sign up: 65 unless you change it. |
| `max_accounts_per_user` | How many accounts one person can sign up. |
| `allow_unlinked` | Lets you add accounts that aren't linked to a Discord user. Turn it on if many members haven't linked theirs yet. |
| `allow_multi_signup` | Lets an account be on more than one CWL roster. Normally it can only be on one. |
| `allow_group_selection` | Whether players choose their own answer. They do unless you turn it off. |
| `import_members` | Signs up everybody who is in the clan now, as available all 7 days. |
| `roster_role` | A Discord role for everybody who signs up. It's taken back when they leave the roster. |
| `start_time` | When CWL starts. You only need it for a ping before the start. |
| `scoring` | What the [suggested lineup](#how-the-points-work) cares about most. |
| `sort_by`, `color` | The order of the players, and the color of the post. |

`/roster edit` changes any of this later, the name too.

### What players do

1. Press **Sign up** on the post. If the bot doesn't know them yet, it asks once which player they are.
2. Pick their accounts, if they have more than one.
3. Press an answer: **Available all 7 days**, **Available to sub** or **Not participating**.

**Sign up** again changes the answer, and **Opt out** takes an account off. Both work until signups
close. Once a leader has put somebody into the lineup, only a leader can move them. `/roster signup` and
`/roster optout` do the same as the buttons.

<figure class="post">
<div class="post-card">
<p class="post-title">January CWL</p>
<p>Champion League I · <code>24/65</code> signed up<br>⏱️ Signups close in 2 days</p>
<p><b>Confirmed</b> · 15</p>
<pre>
 1 510 #2PP0JCCL Alice
 2 505 #8QQ2LYGR Bob
 … and 13 more</pre>
<p><b>Rotators</b> · 2</p>
<pre>
 1 498 #9CV2QLPR Cara
 2 495 #2YJ8LGQU Dan</pre>
<p><b>Substitutes</b> · 1</p>
<pre>
 1 480 #L0PQ8VYC Erin</pre>
<p><b>Available all 7 days</b> · 6</p>
<div class="post-buttons"><span class="green">Sign up</span><span class="red">Opt out</span><span>Refresh</span><span>⚙️</span></div>
</div>
<figcaption>The roster's post, with made-up players: hero levels, tag and name. A ○ behind a name means
that the player isn't in the clan right now.</figcaption>
</figure>

### What the groups mean

| Group | Who is in it |
| --- | --- |
| **Confirmed** | The team that starts on day 1. |
| **Rotators** | They belong to the team too, but don't start on day 1. They take turns with the others on later days. |
| **Substitutes** | Backups for when somebody can't play. They're chosen from players who signed up to sub, or for fewer than 7 days. |
| **Available all 7 days** | Players who said they can play every day. |
| **Available to sub** | Players who said they can step in. |
| **Not participating** | Players who said no. They don't take up a place and aren't pinged. |

Leaders fill the first three, and players choose between the last three. Whoever is still in one of the
two "Available" groups once the lineup is made wasn't picked.

🔒 You can add answers of your own, for example for players who can only play on some days:

```text
/roster groups create roster:January CWL name:Available 3-6 days
```

The bot understands such names. "Available 3-6 days", "Fewer than 7 days", "Some days" and "Backup" all
mean that a player can be a substitute. `/roster groups edit` renames a group, `/roster groups delete`
removes one, and `/roster groups list` shows them all.

### Get everybody to answer

🔒 `/roster ping` pings one of these. It shows you how many first, and asks before it sends anything:

| Who to ping | Who that is |
| --- | --- |
| **Unregistered** | In the clan and allowed to sign up, but they haven't answered |
| **Missing** | Signed up, but not in the clan |
| **Everyone signed up** | Everybody on the roster, except who isn't participating |

Or let the bot ping whoever hasn't answered, a day before signups close:

```text
/roster autoping set roster:January CWL hours_before_end:24
```

With `hours_before_start` it goes out before the roster's start time instead. `/roster autoping off` stops
it.

Discord can only ping players who have linked their account. The answer tells you how many it can't
reach.

### Change who is on it

🔒 Press **⚙️** on the roster's post. A form opens with a box for each group:

- **Delete a line** to take that player off the roster.
- **Move a line** to another box to put the player into that group.
- **Add a line** with a tag to add somebody. You can paste a whole list; only the tags count.

The next page shows what would change, and **Save** does it.

There are commands for all of it, too:

| Command | What it does |
| --- | --- |
| `/roster manage players` | Opens the same form |
| `/roster manage add` | Adds players by their tags, or all accounts of a Discord user |
| `/roster manage remove` | Takes players off |
| `/roster manage move` | Puts players into another group, or on another roster |
| `/roster close` and `/roster open` | Stops signups, or allows them again |
| `/roster clear` and `/roster delete` | Removes every signup, or the whole roster. Both ask first. |
| `/roster list` and `/roster show` | Lists your server's rosters, or shows one of them |
| `/roster export` | Downloads a roster as a spreadsheet |

The roster's rules count for leaders as well. If the bot can't add somebody, it tells you why.

## 2. Pick the lineup

### Get a suggestion

```text
/roster suggest roster:January CWL
```

Everybody who signed up gets points. Then the bot fills the lineup:

1. **Confirmed:** the 15 best players who can play all 7 days. If there are fewer than 15, the best
   backups fill the gaps.
2. **Rotators:** the next 2 who can play all 7 days.
3. **Substitutes:** the 3 best backups. If nobody signed up as a backup, there are none.
4. **Not picked:** everybody else, with their points.

`size`, `rotators` and `substitutes` change these numbers. There are 2 rotators for every 15 players
unless you say otherwise, so a team of 30 gets 4. With `cwl_seasons` the bot looks at more or fewer CWLs
than the last 3, and with `ranked_weeks` at more or fewer weeks of ranked attacks than the last 4.

<figure class="post">
<div class="post-card">
<p class="post-title">Suggested lineup · January CWL</p>
<p><b>24</b> players to choose from</p>
<pre>
 # CWL WAR STR PTS NAME
<b>Confirmed · 15</b>
 1  84  78 100  85 Alice
 2  79  75  99  81 Bob
 … and 13 more
<b>Rotators · 2</b>
16  61  70  97  69 Cara
17  60  66  98  67 Dan
<b>Substitutes · 1</b>
19  58  61  92  63 Erin 🔁
<b>Not picked · 6</b>
18  59  60  95  64 Finn
 … and 5 more</pre>
<div class="post-buttons"><span class="green">Apply lineup</span><span>Post for everyone here</span><span>Change weights</span></div>
</div>
<figcaption>Only you see the suggestion. 🔁 marks players who signed up as a backup. The columns show the
three parts that count most, then the points.</figcaption>
</figure>

Below the suggestion:

| Button | What it does |
| --- | --- |
| **Why? Pick a player** | Shows where a player's points come from |
| **Apply lineup** | 🔒 Puts everybody into their group. It lists what would change and asks first. |
| **Post for everyone here** | 🔒 Shows the lineup to the whole channel, without your weights |
| **Change weights** | 🔒 A form with how much each part counts. The bot remembers it for this roster and suggests again. |

**Apply lineup** never removes anybody. Whoever loses a place goes back to the answer they gave. You can
ask for a new suggestion and apply it as often as you like.

### Change the lineup by hand

🔒 Use **⚙️** on the post, or `/roster manage move`. If you want somebody to stay where they are, lock
them:

```text
/roster manage lock roster:January CWL player:#2PP0JCCL
```

Suggestions then work around that player. Somebody locked in **Confirmed** always has their place, and
somebody locked in **Available all 7 days** is never picked. `/roster manage unlock` ends it.

### How the points work

Points go from 0 to 100. They're made of seven parts, and each part has a weight:

| Part | What it looks at |
| --- | --- |
| **CWL**, 35% | The average attack in the last 3 CWLs: stars and destruction. The higher the league, the more it counts. |
| **War**, 25% | The average attack in regular wars of the last 180 days. Hitting a lower Town Hall counts less. |
| **Strength**, 20% | Town Hall, hero levels, and whether the base is rushed |
| **Reliability**, 10% | How many of their war attacks they used. A missed CWL attack counts double. |
| **Ranked**, 5% | The average ranked attack of the last 4 weeks, without today. The higher the league it was made in, the more it counts. Defenses don't count. |
| **Home clan**, 5% | Whether they're in the roster's clan now, and for how long |
| **Activity**, 0% | How long ago they were last seen |

These are the weights a CWL roster starts with, called **CWL first**. There are three more sets, which
you choose with `scoring` in `/roster edit`:

| Set | Weights |
| --- | --- |
| **Balanced** | CWL 25% · War 25% · Strength 20% · Reliability 15% · Home clan 5% · Activity 10% |
| **Strength first** | CWL 15% · War 15% · Strength 50% · Reliability 10% · Activity 10% |
| **Ranked first** | CWL 25% · War 15% · Strength 20% · Reliability 10% · Ranked 30% |

With **Change weights** you set your own.

Good to know:

- **Days somebody didn't play don't count against them.** It's always the average attack. An attack that
  was missed counts under Reliability.
- **A ranked attack counts by the league the player was in that week.** Moving up doesn't make older
  attacks worth more, and moving down doesn't make them worth less.
- **Players who are new to the bot** may have fewer ranked attacks here than they made. The game only tells
  the bot about their running and their last tournament, whatever number of weeks you choose. It keeps no
  log of Legend League I, so attacks there only count when the bot has recorded them itself.
- **CWLs in other clans count too.** If a player was in a clan that isn't linked here, the bot looks
  that CWL up in the public archive of [ClashKing](https://clashk.ing). This can make the first
  suggestion of a new roster a few seconds slower.
- **A few attacks say little,** so the fewer there are, the closer the result stays to the average.
- **Nothing on record shows as —** and counts as average. In CWL it's the average in the lowest league
  that one of the others played in, and in Ranked the average in the player's own league.

What an attack counts in each league, compared with the same attack in the highest one:

| War league | A CWL attack counts |
| --- | --- |
| Legend | 100% |
| Titan I / II / III | 94% / 88% / 83% |
| Champion I / II / III | 78% / 73% / 69% |
| Master I / II / III | 65% / 63% / 61% |
| Crystal I / II / III | 59% / 57% / 56% |
| Gold I / II / III | 54% / 52% / 51% |
| Silver I / II / III | 49% / 48% / 46% |
| Bronze I / II / III | 45% / 45% / 44% |
| Unranked | 43% |

| Ranked league | An attack counts |
| --- | --- |
| Legend I | 100% |
| Legend II | 75% |
| Legend III | 64% |
| Electro 33 / 32 / 31 | 61% / 58% / 56% |
| Dragon 30 / 29 / 28 | 54% / 52% / 50% |
| Titan 27 | 49%, and a little less with every league below |

### Set it in the game

When you sign the clan up for CWL in the game, choose everybody from **Confirmed**, **Rotators** and
**Substitutes**. Only players on that list can play this CWL, so don't forget the backups. From then on
you change the lineup in the game before each round, and that's when your rotators take their turns.

## 3. More than one clan

Does your clan family have several CWL rosters? Then players who weren't picked for one clan can be
picked for the next.

🔒 Start with the clan in the highest league. After **Apply lineup**, press **Pass on … players**. The
page shows where everybody would go and who stays, and **Move … players** does it. Then suggest a
lineup for the next clan, and so on.

- **Their answer goes with them.** Who can play all 7 days still can in the next clan.
- **The next clan** is the one in the highest league that isn't above theirs and doesn't have a lineup
  yet. The menu on the page lets you pick another one.
- **These stay:** Confirmed, Rotators, Substitutes, Not participating, locked players, and whoever the
  other roster's rules don't allow.
- **Undo** takes it back for about 10 minutes.
- **Always after Apply** does it by itself from then on, on every CWL roster of your server.

Did you make the lineup by hand? `/roster manage passon` opens the same page.

## 4. During CWL

### Posts and reminders

🔒 Switch these on before the first round:

| Command | What you get |
| --- | --- |
| `/logs panel` | Tick what you want posted, pick a channel, and press **Switch on**. **War start / end** posts every CWL round, **CWL lineup changes** says who comes in and who goes out, **CWL attack feed** shows each attack, and **CWL missed attacks** says who didn't attack. |
| `/reminders create` | With `type:Clan War League` and `duration:4h`, it pings whoever still has to attack 4 hours before a round ends. |
| `/live cwl` | One message with the current round that updates itself |
| `/autorole wars` | A Discord role for everybody in the lineup while the war runs |

### Look things up

| You want to know | Command |
| --- | --- |
| How are we doing? Standings, medals, who moves up or down | `/cwl stats` |
| Who still has to attack, and who missed? | `/cwl attacks` |
| Who plays in the next round, on both sides? | `/cwl lineup` |
| How did one round go? | `/cwl round` |
| How many stars does each player have? | `/cwl stars` |
| How did one player do, round by round? | `/cwl history` |
| How strong are the other clans? | `/cwl members` |

## 5. A base for every round

🔒 The bot can give every player in the lineup a base for each round, and make sure that the clan
doesn't use the same one twice in a CWL.

1. Run `/bases panel` and press **Add base** for every layout you have: the Town Hall, a picture, a name
   and the link.
2. Press **Settings**, pick a channel, and switch **CWL bases** on.
3. When a round's preparation starts, the bot posts who gets which base in that channel. Leaders can
   **Change a base**, **Re-pick** the ones that haven't gone out, or **Send now**. Otherwise the bases go
   out by themselves after 3 hours.
4. Every player gets their base with a button to copy it, and presses **Base set ✅** when it's done.
   Whoever hasn't gets one reminder 4 hours before the battle starts.

If the lineup changes during preparation, the bot follows: whoever comes in gets a base.

What you can choose under **Settings**:

| Setting | What it does |
| --- | --- |
| **Delivery** | How players get their base: by DM, in the channel, or both |
| **New bases** | How often a player gets a new one: every round, every 2 or 3 rounds, or never |
| **Only if 3-starred** | Only players whose base was 3-starred get a new one |
| **Auto-send** | Whether bases go out by themselves, and how long after preparation starts |
| **Reminders** | The reminder for players who haven't set their base |
| **Reuse when out** | Sends a used base again when no fresh one is left |

A new base every round for 15 players takes 105 bases. With **New bases: never**, 15 are enough. Every
player needs one for their own Town Hall.

The bases work without CWL as well:

| Command | What it does |
| --- | --- |
| `/bases add`, `/bases edit`, `/bases delete` | The same as in the panel |
| `/bases list` | Your bases, and how often each was used this CWL |
| `/bases post` | Posts a base with a button to copy it. `/bases voting` lets your clan vote on posted bases. |
| `/bases usage` | Who had which base in which round |
| `/bases use`, `/bases unuse` | Marks a base as used, or takes that back, if you gave it out yourself |

## 6. After CWL

- `/cwl stars` and `/cwl history` have the final numbers. Both also show earlier seasons.
- `/export cwl` downloads every attack as a spreadsheet, and `/export missed` every missed one.
- For next month, copy the roster. That keeps its settings and groups, but not its players:

```text
/roster clone roster:January CWL new_name:February CWL
```

Then set the new deadline with `/roster edit` and post it.

## If something looks wrong

| What you see | What to do |
| --- | --- |
| "Loading options failed" or "This command is outdated" | The bot was updated while your Discord was open. Press Ctrl+R (Cmd+R on a Mac), or close the app on your phone and open it again. |
| **Sign up** is gray | Signups are closed. `/roster open` opens them again. If the deadline has passed, that removes it, so set a new one with `/roster edit`. |
| A player can't be added | The bot says why. Mostly the account isn't linked (`/link create`, or allow unlinked accounts with `/roster edit`), or it's on another CWL roster. |
| No substitutes in the suggestion | Nobody signed up as a backup. That's fine: the rest of the lineup is still complete. |
| Somebody is missing from the suggestion | They're not participating, on another CWL roster, or outside the roster's Town Hall or hero limits, or their account isn't linked. **Not eligible** in the suggestion says who and why. |
| A player's CWL or Ranked shows — | No attacks were found in the last 3 CWLs, or in the last 4 weeks of ranked. If the suggestion says that ClashKing didn't answer, or that ranked attacks couldn't be looked up, run it again in a few minutes. |
| The bot doesn't post | Run `/debug` in that channel. It shows which permission is missing. |

Every command with its options is on the [commands page](commands.md#rosters).
