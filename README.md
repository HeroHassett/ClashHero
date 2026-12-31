<p align="center">
  <img src="docs/assets/img/banner.jpg" alt="ClashHero" width="720">
</p>

<p align="center">
  <b>Legend tracking, CWL rosters, war stats, live logs and reminders for Clash of Clans clans,<br>
  free in your Discord server.</b>
</p>

<p align="center">
  <a href="https://discord.com/oauth2/authorize?client_id=1568779035805356042&scope=bot+applications.commands&permissions=275281071168"><b>Add to Discord</b></a>
  &nbsp;·&nbsp;
  <a href="https://herohassett.github.io/ClashHero/">Website</a>
  &nbsp;·&nbsp;
  <a href="docs/commands.md">Commands</a>
  &nbsp;·&nbsp;
  <a href="mailto:clashherobot@gmail.com">Contact</a>
</p>

---

ClashHero watches your clans around the clock and keeps the numbers ready when you need them,
so leaders spend less time on spreadsheets and more time attacking.

- **Free, no paywalls.** Every feature is available to every server. There are no premium tiers.
- **No account access.** It only reads public data, nearly all of it from Supercell's official API, and
  never asks for or signs in to anyone's game account.
- **170+ slash commands**, all listed on the [commands page](docs/commands.md). There are step-by-step
  guides for [Clan War League](docs/cwl-guide.md), [push events](docs/push-event-guide.md) and
  [clan requirements](docs/requirements-guide.md).

<table>
  <tr>
    <td width="50%">
      <a href="docs/assets/img/legend-season.webp"><img src="docs/assets/img/legend-season-1200.webp" alt="A legend season on one card: trophies and global rank now, average offense and defense, every day's trophies as a line and in numbers, and how many stars the attacks and defenses ended with."></a>
    </td>
    <td>
      <a href="docs/assets/img/cwl-standings.webp"><img src="docs/assets/img/cwl-standings-1200.webp" alt="Clan War League standings of eight clans after round 5: places, stars and destruction, with arrows for promotion and demotion and the medals to expect."></a>
      <br><br>
      <a href="docs/assets/img/clan-activity.webp"><img src="docs/assets/img/clan-activity-1200.webp" alt="A clan's activity in every hour of the day over the last 7 days, busiest from 18:00 to 21:00."></a>
    </td>
  </tr>
</table>

<p align="center"><sub>What the bot posts for <code>/legends logs</code>, <code>/cwl stats</code> and <code>/clan activity</code>. Players and clans are made up.</sub></p>

## Features

**Legend and ranked tracking.** Every ranked attack and defense with the opponent, stars,
destruction and army used. Alerts by DM or in a channel, with one-tap views of your day and your
opponent's, and a reminder an hour before the day ends if you still have attacks left. Day, week
and season logs with a season-so-far chart, live leaderboards and global rankings.

**Push events.** Offer prizes for your clan's best season finishes, by place in the clan or global
rank. The standings update every day, for everyone to see or only for your leaders. When the season
ends, leaders get who finished where, who won what and who didn't qualify. Look up any player's place,
or every rule they broke.

**War and CWL.** The result of every war and CWL round with the best attackers and who missed, a
post when a CWL round's preparation starts, standings with promotion, demotion and projected medals,
target calling, hit rates by Town Hall difference, defense holds and every member's history.

**CWL rosters.** Signup buttons, groups and eligibility rules, with lineups suggested from who signed
up, by their real war and CWL hit rates. You decide what counts most, every suggestion says why, and
players you lock stay where they are. Automatic reminders for anyone who hasn't signed up.

**Live logs.** Joins and leaves (and where members went next), donations, role changes, upgrades,
super troop boosts, war attacks, raids, Clan Games and clan setting changes, posted as they happen.

**Reminders.** Ping only the members with attacks left before war, CWL, raid weekend or Clan Games
ends, filtered by Town Hall, clan role and war type.

**Capital and Clan Games.** Raid weekend summaries, capital gold contributions and Clan Games
progress, tracked automatically.

**Bases.** A base library with copy links and voting. In CWL, ClashHero picks every player a base
they haven't used yet for each round, sends it by DM or in a channel and reminds anyone who hasn't
set it. If you prefer, only players who were 3-starred get a new one. Leaders can change any pick
first. Turn it on under **Settings** in `/bases panel`.

**Clan requirements.** Set what it takes to join a clan and to stay in it: Town Hall, league and rushed
heroes, wars and missed attacks, three-star rate, raids, Clan Games, donations and activity. Every rule is
optional. Check which of your clans somebody may join, and let your leaders know about new members below
the rules, reached limits and how the season went. ClashHero only names people. What happens next is up to
you.

**Autoroles and moderation.** Roles by clan role, Town Hall, league and war lineup that change as
soon as someone joins, leaves or is promoted, nicknames from templates, and ban or weighted strike
records that alert you when a flagged player joins.

**Boards and exports.** Leaderboards posted daily, weekly or at season end, or kept up to date in
one message, a personal `/todo` for every member, and CSV exports of members, wars, CWL, capital and
more.

## Getting started

1. **[Add ClashHero](https://discord.com/oauth2/authorize?client_id=1568779035805356042&scope=bot+applications.commands&permissions=275281071168)**
   to your server.
2. **Connect your clan** with `/setup clan` and your clan tag. Tracking starts right away.
3. **Turn on what you want**, for example `/logs panel` for log channels, `/live war` for a war
   message that keeps itself up to date, or `/reminders create` for attack pings.
4. **Have members link their accounts** with `/link create` and their player tag, then try
   `/todo` and `/help`.

Commands that change server settings need **Manage Server**, or a manager role you choose with
`/config roles`. Whatever ClashHero posts can go to a channel or a thread. To let it post in a private
channel, add it to that channel, or to its category, in the channel's permissions. In a private
thread, mention it once. Run `/debug` to see what's missing, in the channel you use it in and
everywhere ClashHero posts.

## Good to know

- Detailed history (wars, Clan Games, activity) starts from the moment ClashHero begins tracking
  a clan or player. Donations are the exception: for the running season, ClashHero takes the
  members' numbers from the game.
- Ranked trophies per battle are worked out from the stars and destruction in each player's battle
  log. For the few battles missing there, ClashHero goes by the trophy change and marks them.
- `/top players` shows the top 200, all the game publishes while a season is running. Legend cards
  and logs also show ranks beyond that, which ClashHero works out itself once a day from the Legend
  League I players it knows.
- During Clash of Clans maintenance, ClashHero says so and picks up again on its own. `/status`
  shows whether everything is running.

## Privacy

`/privacy mydata` shows what kind of data is saved with your Discord ID, and `/privacy delete`
deletes it or takes your ID off it. When ClashHero is removed from a server, everything set up for
that server is deleted. See the [Privacy Policy](docs/privacy-policy.md) and
[Terms of Service](docs/terms-of-service.md).

## Self-hosting

ClashHero is open source, so you can also run your own copy. You'll need a Discord bot token, a
Clash of Clans developer account and an always-on machine (a Raspberry Pi or small VPS is plenty).
With Docker:

```bash
git clone https://github.com/HeroHassett/ClashHero.git
cd ClashHero
cp .env.example .env   # add your Discord token and Clash of Clans API login
docker compose up -d --build
```

The [self-hosting guide](docs/self-hosting.md) covers creating the Discord app, getting API
access, updating ClashHero, backups, game icons and keeping up with game updates.

## Contributing

Bug reports and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for the
development setup and how the code is organized.

## License

[MIT](LICENSE)

---

<sub>This material is unofficial and is not endorsed by Supercell. For more information see
Supercell's Fan Content Policy: www.supercell.com/fan-content-policy.</sub>
