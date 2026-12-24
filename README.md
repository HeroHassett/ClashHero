<p align="center">
  <img src="docs/assets/img/banner.jpg" alt="ClashHero" width="720">
</p>

<p align="center">
  <b>Legend tracking, CWL rosters, war stats, live logs and reminders for Clash of Clans clans,<br>
  free in your Discord server.</b>
</p>

<p align="center">
  <a href="https://discord.com/oauth2/authorize?client_id=1568779035805356042&scope=bot+applications.commands&permissions=403164224"><b>Add to Discord</b></a>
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
- **No account access.** It only reads Supercell's official public API and never asks for or signs
  in to anyone's game account.
- **170+ slash commands**, all listed on the [commands page](docs/commands.md).

## Features

**Legend and ranked tracking.** Every ranked attack and defense with the opponent, stars,
destruction and army used. Alerts by DM or in a channel, with one-tap views of your day and your
opponent's, and a reminder an hour before the day ends if you still have attacks left. Day, week
and season logs with a season-so-far chart, live leaderboards and global rankings.

**Push events.** Offer prizes for your clan's best season finishes, by place in the clan or global
rank. The standings update every day, and when the season ends leaders get who finished where, who
won what and who didn't qualify.

**War and CWL.** Hit rates by Town Hall difference, missed attacks, defense holds, target calling,
CWL standings and round-by-round history for every member.

**CWL rosters.** Sign-up buttons, groups and eligibility rules, with lineups suggested from your
members' real war and CWL hit rates. Automatic reminders for anyone who hasn't signed up.

**Live logs.** Joins and leaves (and where members went next), donations, role changes, upgrades,
super troop boosts, war attacks, raids, Clan Games and clan setting changes, posted as they happen.

**Reminders.** Ping only the members with attacks left before war, CWL, raid weekend or Clan Games
ends, filtered by Town Hall, clan role and war type.

**Capital and Clan Games.** Raid weekend summaries, capital gold contributions and Clan Games
progress, tracked automatically.

**Bases.** A base library with copy links and voting, and a record of which layouts you've already
used in this month's CWL, round by round.

**Autoroles and moderation.** Roles by clan role, Town Hall, league and war lineup, nicknames from
templates, and ban or weighted strike records that alert you when a flagged player joins.

**Boards and exports.** Leaderboards posted daily, weekly or at season end, a personal `/todo` for
every member, and CSV exports of members, wars, CWL, capital and more.

## Getting started

1. **[Add ClashHero](https://discord.com/oauth2/authorize?client_id=1568779035805356042&scope=bot+applications.commands&permissions=403164224)**
   to your server.
2. **Connect your clan** with `/setup clan` and your clan tag. Tracking starts right away.
3. **Turn on what you want**, for example `/logs panel` for log channels, `/live` for
   auto-updating war and Clan Games messages, or `/reminders create` for attack pings.
4. **Have members link their accounts** with `/link create` and their player tag, then try
   `/todo` and `/help`.

Commands that change server settings need **Manage Server**, or a manager role you choose with
`/config roles`.

## Good to know

- Detailed history (wars, Clan Games, activity) starts from the moment ClashHero begins tracking
  a clan or player. Donations are the exception: for the running season, ClashHero takes the
  members' numbers from the game.
- Ranked trophies per battle are worked out from each player's battle log. When an attack and a
  defense land between two checks (about a minute apart), the split between them can be
  approximate.
- Global rankings cover the top 200 players the API returns.
- During Clash of Clans maintenance, ClashHero says so and picks up again on its own. `/status`
  shows whether everything is running.

## Privacy

`/privacy mydata` shows everything ClashHero stores that's linked to you, and `/privacy delete`
removes it. Removing the bot from a server deletes that server's data. See the
[Privacy Policy](docs/privacy-policy.md) and [Terms of Service](docs/terms-of-service.md).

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
access, game icons, backups and keeping up with game updates.

## Contributing

Bug reports and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for the
development setup and how the code is organised.

## License

[MIT](LICENSE)

---

<sub>This material is unofficial and is not endorsed by Supercell. For more information see
Supercell's Fan Content Policy: www.supercell.com/fan-content-policy.</sub>
