# AGENTS.md — NBA franchise simulator

Possession-by-possession NBA game simulator with season, league and MyLeague (franchise) modes.
Start a session with `STATUS.md` (current goal and next step). Design history: `RFC.md`,
`ARCHITECTURE.md`; operations: `RUNBOOK.md`.

## Stack and layout
- FastAPI + SQLAlchemy 2.0 + PostgreSQL 16 + Alembic, in Docker Compose. Frontend: React 18 + Vite + Vitest (`frontend/`).
- Container runs Python 3.12, but model/schema files keep **3.9 syntax** (`Optional[X]`, `List[X]`, `Dict[K, V]`). Route files may use built-in generics.
- `app/services/` — the engine. `game_simulator.py` (game loop, `_GameSim`), `possession.py` (`resolve_possession`), `possession_events.py` + `box_score.py` (typed events → derived box score), `roster.py` (loader), `rotation.py`, `modifiers/` (probability deltas), `sim_config.py` (every toggle + presets), `season_simulator.py` / `league_simulator.py` / `myleague_engine.py` (the three runners).
- `app/api/` — routes; `app/api/schemas/simulations.py` maps preset names to configs.
- `app/ingestion/` — NBA data pulls (`nba_client.py`, `jobs.py`, `rosters.py`).
- `validation/` — offline research harnesses (rating backtest, trade value). Never imported by `app/`.
- `scratch/` — gitignored operator tools (see `scratch/README.md`); some are permanent. Do not bulk-delete.

## Commands
- Start: `docker compose up -d postgres api` (API on :8000, reloads on change); UI: `cd frontend && npm run dev` (:5173).
- Backend tests: `docker compose run --rm api sh -c "pip install pytest httpx pytest-asyncio -q 2>/dev/null && python -m pytest tests/ -q -p no:warnings 2>&1 | tail -3"` (pytest is not in the image; ~1-5 min).
- Frontend tests: `cd frontend && npm test`.
- Migrations: `docker compose run --rm api alembic upgrade head`. For another DB pass `-e DATABASE_URL=...` to `docker compose run`.
- Run a module against a DB: `scripts/vrun <database> <module>`.
- Refactor fence (whole-result hashes, ~200 games): `docker compose run --rm api python -m scratch.refactor_fence_simulate_game > before.json`, then re-run and `cmp`.

## Engine rules (non-negotiable; flag before bypassing)
1. `overall_rating` is display only, never a sim input.
2. Tendencies = what a player does; attributes = how well. Keep them separate.
3. Modifiers return probability deltas (`ModifierAdjustments`), never write ratings, never persist across games, always behind a `SimConfig` toggle.
4. Outcomes emerge from possessions: context → decision → matchup → outcome. Never compute expected points and work backward.
5. Anything that adds possessions must report its contribution (pace budget).
6. New systems plug into `resolve_possession`; no parallel resolution paths.
7. In-possession rates are per opportunity (per possession / per attempt), never per minute or per game.
- The box score is **derived** from the typed event stream (`derive_box_score`), not accumulated in `resolve_possession`.

## Things newcomers get wrong
- **`SimConfig()` defaults are mostly OFF.** Real runs use presets (`DRAMA_M3`, `DRAMA_M3_SEASON` for season/MyLeague). Testing a change on bare `SimConfig()` proves little.
- **A season's roster = its own stat rows.** `load_roster` joins `player_season_stats` / `player_attributes` / `player_tendencies` for that season; no rows means zero players. Only `2025-26` uses live `players.team_id` (`CURRENT_ROSTER_SEASONS`).
- **Behavior changes need fences.** Anything touching the engine must keep `tests/test_box_score_derivation_fixture.py` green, or be an intended change with the fixture regenerated and explained.
- **Tests hit the real dev database** (`nba_predictor`), not a throwaway one. Do not write tests that mutate shared rows.
- **Module caches are keyed by season only** (`_ZONE_PRIOR_CACHE`, `_LEAGUE_DEF_CACHE`, `_ACTIVE_TARGET_CACHE`). Two different datasets for the same season in one process will collide.
- **Locked seasons 2022-23 to 2025-26** are closed for rating validation (`RATING_BACKTEST_PROTOCOL.md`). `validation/ratings/lockguard.py` and a Claude Code hook (`.claude/hooks/protect_lock.py`) block ad-hoc queries naming them; production code may read them.
- **Roster snapshots** (`roster_snapshots`, `roster_assignments`) are immutable once sealed (DB trigger). Pull new ones with `python -m app.ingestion.rosters <season>`.
- **NBA data is private, non-commercial** (NBA.com Terms §9). Raw payloads live in gitignored `data/raw/`; never commit them.
- **Prefer measured constants** over heuristics, and diagnose before tuning. Many past "fixes" were reverted (see memory/RFC); check history before re-trying an idea.

## Conventions
- Comments explain why, not what. No defensive error handling for states the engine cannot reach.
- Schema changes: additive Alembic revisions with a working `downgrade()`, rehearsed on a scratch DB restored from `pg_dump` before production.
- Commits are small and single-purpose; commit messages state what changed and why.
