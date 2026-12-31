---
title: Push event guide
description: "Give prizes for your clan's best Legend League finishes: set up a push event, follow the standings, and see who won what."
---

# Push event guide

A push event gives prizes for your clan's best Legend League finishes of a season. ClashHero keeps the
standings, checks who qualifies, and tells the leaders who won what. It never pays anybody: handing out
the prizes stays with you.

## The short version

1. Run `/pushevent create` and pick a channel for the leaders.
2. Fill in the [form](#the-form): the prizes, the players, and how many days they have to be in the clan.
3. Check the [preview](#the-preview) and press **Post it**.
4. When the season is over, the leaders get the [results](#when-the-season-is-over) by themselves.
5. Run `/pushevent results` and press **Post winners**, or copy the list for a post of your own.

> **Who can do what?** The commands are for leaders: they take **Manage Server** or the bot manager role,
> which you set with `/config roles`. Players don't have to do anything. They just push. If they want to
> know where they stand, they can use [`/pushevent place`](#one-players-place).

## How somebody wins

There are two kinds of prizes. Use one of them, or both:

| Kind | Who gets it |
| --- | --- |
| **Place in the clan**, like "1st $50" | The players with the most trophies in your clan when the season ends |
| **Global rank**, like "Top 250 $20" | Everybody in the event who finishes that high in the whole game |

**The two add up.** Say Alice finishes 1st in the clan and #219 in the world. She gets $50 for her place
and $20 for the top 250, so $70 in all.

**Within one kind, only one prize counts:** the one for the smallest range. With "Top 100 $25" and
"Top 250 $20", rank #80 gets $25, not $45.

To qualify, a player needs to:

- finish the season in Legend League I
- be in the clan at enough of the season's daily resets (05:00 UTC). It's 14 unless you change it.
- be in the clan at the last reset, when the season ends

If somebody doesn't qualify, everybody below them moves up a place.

## Set it up

### The command

```text
/pushevent create leaders_channel:#leaders clan:Ravens
```

| Option | What it does |
| --- | --- |
| `leaders_channel` | Where the leaders get the results when the season ends. This one is needed. |
| `channel` | A public channel for the standings and the winners. [Without it](#without-a-public-channel), only the leaders see them. |
| `clan` | Which clan it's for |
| `season` | This season, the next one, or the last one. It's this season unless you pick another. |
| `players` | Who the list of players starts with: everyone in the clan, or only those in Legend I |
| `cwl_check` | Whether the bot looks for [missed CWL attacks](#missed-cwl-attacks) before you pay. It does unless you turn it off. |

Both channels can be threads.

### The form

| Box | What to write |
| --- | --- |
| **Prizes by place in the clan** | One prize per line, as below |
| **Prizes by global rank** | One prize per line, as below |
| **Players** | One tag per line. The list is already filled in: delete whoever isn't taking part, and add who's missing. Only the tags count, so it doesn't matter if somebody changes their name. |
| **Days in the clan** | How many of the season's 28 daily resets a player must be there for. With 0, only the last one counts. |
| **Note** | Anything else your players should know. It's shown with the rules. |

Prizes by place can look like this:

```text
1st $50
2nd $40
3rd: Gold Pass
4th-10th $10
```

And prizes by global rank like this:

```text
Top 100 $25
Top 250 $20
```

A prize that isn't money needs a colon in front, like the Gold Pass above. You can also mix them:
`1st: $50 + Gold Pass`. If a line could mean two things, the bot doesn't guess: the preview tells you
what to write instead.

### The preview

Next, only you see the post as it will look, and what to check before it goes out. **Post it** starts
the event, **Edit** opens the form again with everything you typed, and **Cancel** throws it away.

## During the season

### The standings

The standings update after every daily reset. This is what everybody sees in the public channel:

<figure class="post">
<div class="post-card">
<p class="post-title">Push event · Nov 30 – Dec 28, 2026</p>
<p>⏱️ Season ends in 4 days · as of today's reset</p>
<pre>
# CUPS RANK DAY WIN NAME
1 5414  219  24 $70 Alice
2 5350  640  24 $40 Bob
3 5228 1830  24 $30 Cara
4 5199 2410  24 $10 Dan</pre>
<p><b>Rules</b></p>
<ul>
<li>Places go by trophies when the season ends. Only Legend League I counts.</li>
<li>Be in the clan for <b>14</b> daily resets, and at the last one.</li>
<li>Players who don't qualify are skipped, and everyone below moves up a place.</li>
<li>A missed attack in December's or January's CWL, on any of your accounts, can still cost a prize.</li>
</ul>
<p><b>Not counted</b><br>Not enough days in the clan: <b>Erin</b> 12 at most</p>
</div>
<figcaption>CUPS: trophies. RANK: the global rank. DAY: how many daily resets they were in the clan for so
far. WIN: what they'd get if the season ended now.</figcaption>
</figure>

Leaders can run `/pushevent results` at any time. It shows the same and more, only to them.

### One player's place

To see how one player stands, use their tag, or their name in the event:

```text
/pushevent place player:#2PP0JCCL
```

Only you see the answer. It starts with their place and their prize. If they don't qualify, it lists
every rule they broke:

<figure class="post">
<div class="post-card">
<p class="post-title">Push event · Nov 30 – Dec 28, 2026</p>
<p><b>Erin</b> has no place: they didn't qualify.<br>Otherwise they'd have finished <b>2nd</b> and won
<b>$40</b>.<br><small>🏆 5,391 · global #302 · #2PP0JCCL</small></p>
<p>🏆 <b>Final standings</b>, from the game's official ranking.</p>
<p><b>Didn't qualify</b></p>
<p>❌ In the clan at only <b>8</b> daily resets, <b>14</b> needed<br>
<small>There at the resets of Dec 9 – Dec 16</small><br>
❌ Not in the clan when the season ended</p>
</div>
<figcaption>A player who left the clan twelve days before the end, with a made-up name.</figcaption>
</figure>

It works while the event is running and after it's over. For an older event, pick it in the `event`
option.

Everybody can use this command for events with a public channel that they can read. For an event
[without a public channel](#without-a-public-channel), it only answers the leaders. If the public channel is
a private thread, players have to use the command in that thread. Why you counted or skipped somebody is for
the leaders too: other players only read that the leaders decided it.

Leaders also get a button, **Post for everyone here**, that shows the answer to the whole channel, for
example when a player asks there.

### Change something

| Command | What it does |
| --- | --- |
| `/pushevent add` | Adds players: their tags, or the names of clan members, separated by commas |
| `/pushevent remove` | Takes a player out |
| `/pushevent edit` | Changes the prizes, days and note, or moves the posts to another channel |
| `/pushevent decide` | [Counts or skips](#decide-for-yourself) a player, whatever the rules say |
| `/pushevent delete` | Deletes the event and its standings. It asks first. |

If you have two events, say this season's and the last one's, add `event:` to pick the right one.

Somebody new in the clan isn't added by themselves. The standings tell them until when joining is still
worth it, and to ask a leader.

## When the season is over

The game takes a while to publish its final ranking. Until then the standings say that they aren't
final. Once it's there, the leaders get a post in their channel with:

- who won what, with trophies, global rank, tag and Discord user
- who they still have to [decide](#decide-for-yourself) on
- who didn't qualify, and why
- who would have won something but isn't in the event

Check it, then run `/pushevent results`:

| Button | What it does |
| --- | --- |
| **Post winners** | Posts the winners in the public channel. Without one, it asks you where. Later it's called **Update winners** and brings that post up to date. |
| **Post full results here** | Shows everybody's place to the whole channel you're in, without the leaders' reasons |
| **Copy as text** | Gives you the winners as text, for a post of your own |

<figure class="post">
<div class="post-card">
<p class="post-title">Push event winners · Nov 30 – Dec 28, 2026</p>
<p>Congratulations to the winners, and thank you to everyone who pushed!</p>
<p>🥇 <b>Alice</b> · <b>$70</b> ($50 + $20)<br><small>🏆 5,414 · global #219</small></p>
<p>🥈 <b>Bob</b> · <b>$40</b><br><small>🏆 5,350 · global #640</small></p>
<p>🥉 <b>Cara</b> · <b>$30</b><br><small>🏆 5,228 · global #1,830</small></p>
<p><b>4th</b> <b>Dan</b> · <b>$10</b><br><small>🏆 5,199 · global #2,410</small></p>
</div>
<figcaption>The winners' post, with made-up players.</figcaption>
</figure>

### Decide for yourself

You have the last word. `/pushevent decide` has three choices:

| Choice | What it does |
| --- | --- |
| **Count them** | The player counts, even if the rules say no. You can do this once the season is over. |
| **Skip them** | The player gets no place, and everybody below moves up |
| **Let the rules decide** | Takes your decision back |

You can add a reason. Only the leaders see it.

Sometimes the bot asks you to decide. If it couldn't read the clan for a few days, for example because
you added the clan in the middle of the season, it can't know who was there. Then it says so instead of
guessing.

### Missed CWL attacks

Do you only pay players who also did their CWL attacks? With `cwl_check` on, the rules say so, and the
leaders get one more message after the first CWL that follows the season. It lists the winners who missed
attacks there, or in a CWL during the season, on any of their linked accounts. So wait with paying until
then. Whether a missed attack costs the prize is up to you: the bot changes nothing by itself.

### If the game corrects its ranking

Now and then the game changes its final ranking a little later. The leaders then get a new post that says
what's different. The public post stays as it is until you press **Update winners**.

## Without a public channel

You don't need a channel for this. If you leave `channel` out, everything goes to the leaders only, and
you decide what the others get to see:

- **Copy as text** gives you the list for a post of your own.
- **Post winners** asks for a channel or thread and posts the winners there.
- **Post full results here** shows everybody's place wherever you ran the command.

You can still add a public channel later, with `/pushevent edit` and its `channel` option.

## If something looks wrong

| What you see | What to do |
| --- | --- |
| "Loading options failed" or "This command is outdated" | The bot was updated while your Discord was open. Press Ctrl+R (Cmd+R on a Mac), or close the app on your phone and open it again. |
| The preview doesn't accept a prize | Give each place or range its own line with its own prize, like `4th-10th $10`. |
| Somebody isn't in the standings | They aren't in the event yet. Add them with `/pushevent add`. |
| Somebody stands under "No rank" | They aren't in Legend League I, or the last ranking didn't have them yet. |
| Somebody asks why they aren't counted | `/pushevent place` lists every rule they broke. |
| Somebody has too few days | They joined late, or weren't in the clan at a reset. `/pushevent place` shows at which resets they were there. If it's wrong, use `/pushevent decide`. |
| A player gets "There's no push event here that you can look up" | They can't read the event's public channel, or it doesn't have one. If it's a private thread, the command only works in there. Or look it up for them and press **Post for everyone here**. |
| The numbers differ from the game | The standings are from the last daily reset. At the end, the game's official ranking counts. |
| The bot doesn't post | Run `/debug` in that channel. It shows which permission is missing. |

Every command with its options is on the [commands page](commands.md#push-events).
