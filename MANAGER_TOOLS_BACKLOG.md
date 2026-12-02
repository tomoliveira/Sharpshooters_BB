# Manager Tools page — backlog

Page: `docs/sharpshooters/manager/index.html`
Live: https://tomoliveira.github.io/Sharpshooters_BB/sharpshooters/manager/

Items Tom parked for later versions (2026-12-02).

## Later versions

| Tool | Buzzer Manager menu | What it needs |
|---|---|---|
| Flag chasing | My Team | Each opponent's country. BBAPI `teaminfo.aspx?teamid=X` per team, stored by `update_db.py`. |
| Draft | My League | Draft / prospect data from BBAPI. Endpoint not mapped yet. |
| Staff Management | Tools | Staff data is already fetched (`staff.aspx`). Needs the tool design. |
| Salary estimation | Tools | On hold. The salary model will be reworked first (`salary-model/`). |
| Skill-based lineup | My Players | Position weights to agree on first. The Lineup tool shows actual minutes until then. |

## Done

- 2026-12-02 — v1: My Team, My Players, My League, Arena Management.
- 2026-12-02 — Cup: `fetch_cup_games()` stores our finished cup games in
  `cup_matches` / `cup_player_games`. Page tab: My League › Cup.
  Open check: the exact BBAPI type string for cup games is not confirmed.
  Any type whose family contains "cup" counts. After the first cup game,
  check `match_types_seen` in the latest snapshot.
- 2026-12-02 — Link to the Manager Tools page on the main report header.
