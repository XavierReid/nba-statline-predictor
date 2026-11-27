"""MyLeague engine — stateful league simulation over the same game engine.

Layered alongside league_simulator (C-1). C-1 is "run 1230 games in a
background task"; this engine is "advance one calendar day at a time,
mutable state between advances, event-sourced availability."

The game engine (game_simulator.simulate_game) is shared. Reproducibility
is guaranteed by _game_seed(root_seed, game_id) making each game's RNG
independent of execution order — so pause-and-resume of a MyLeague run
produces byte-identical SimulatedGame rows to a batch advance covering
the same range.

Design lock (M-1a) fully documented in myleague_state.py header + the
project-next-session-focus memo.
"""
from __future__ import annotations

import random
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models.game import Game
from app.models.myleague import MyLeagueEvent, MyLeagueState
from app.models.simulation import SimulatedGame, SimulationRun
from app.services.game_simulator import load_roster, simulate_game
from app.services.league_simulator import season_bounds, validate_season_schedule
from app.services.myleague_state import (
    AVAILABILITY_EVENT_TYPES,
    EVENT_TRADE,
    InconsistentTradeError,
    MalformedTradeError,
    MyLeagueEventPayload,
    SeasonState,
    apply_events,
    build_state,
    filter_available_players,
    fold_team_overrides,
    parse_trade,
)
from app.services.roster_at_date import (
    canonical_base_team_of,
    load_event_payloads,
    trade_overlay_at_date,
)
from app.services.season_simulator import (
    _game_seed, _persist_game, no_roster_reason, teams_without_roster,
)
from app.services.sim_config import SimConfig


class MyLeagueError(Exception):
    """Base for MyLeague-specific errors that map to 4xx at the API layer."""


class RetroactiveEventError(MyLeagueError):
    """Raised when an event would mutate state at or before an already-
    simulated game's date — violates the historical-immutability invariant."""


class MonotonicTimeError(MyLeagueError):
    """Raised when advance_to's target date < current_calendar_date."""


# Each team must keep at least this many players (with season stats) after every trade.
MIN_ROSTER_AFTER_TRADE = 10


class TradeRejected(MyLeagueError):
    """A TRADE failed validation. `code` is a stable machine-readable reason (the UI and the
    CPU evaluator key off it); the message is the human-readable explanation. Nothing is
    written when this is raised."""
    MALFORMED = "MALFORMED"
    DUPLICATE_TRADE_ID = "DUPLICATE_TRADE_ID"
    AFTER_DEADLINE = "AFTER_DEADLINE"
    NOT_CONTROLLED_TEAM = "NOT_CONTROLLED_TEAM"
    SAME_DAY_RETRADE = "SAME_DAY_RETRADE"
    OWNERSHIP = "OWNERSHIP"
    ROSTER_MINIMUM = "ROSTER_MINIMUM"

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Create + hydrate
# ---------------------------------------------------------------------------

def _scheduled_team_ids(db: Session, season: str) -> set:
    start, end = season_bounds(season)
    rows = db.execute(
        select(Game.home_team_id, Game.away_team_id)
        .where(Game.game_date >= start, Game.game_date <= end)
    ).all()
    return {t for row in rows for t in row}


def create_run(
    db: Session,
    *,
    season: str,
    seed: int,
    controlled_team_id: Optional[int],
    config: Optional[SimConfig] = None,
) -> tuple[SimulationRun, MyLeagueState]:
    """Create a new MyLeague run.

    Validates the season's schedule integrity up-front — MyLeague is only
    supported on seasons that pass the same gate C-1 does (1230/30/82 for
    modern seasons; era-appropriate for others once the validator is
    era-aware). Refusing malformed seasons here saves debugging later.
    """
    integrity = validate_season_schedule(db, season)
    if not integrity.ok:
        raise MyLeagueError(
            f"season {season!r} failed schedule integrity gate: "
            f"{'; '.join(integrity.failures)}"
        )
    empty = teams_without_roster(_scheduled_team_ids(db, season),
                                 lambda t: load_roster(db, t, season))
    if empty:
        raise MyLeagueError(no_roster_reason(season, empty))

    # M-5b calibrated default (2026-08-29 sweep 0.005/0.015/0.018/0.030
    # across 3 seeds × 2024-25):
    #   rate=0.018 → 14 injuries/team-season, 48% rotation-out rate,
    #   20% top-3-out rate, 75 player-games lost/team, min-depth 9
    # These fall in the plausible-NBA hypothesis band; anchors are not
    # verified against a specific data source, so we deliberately don't
    # tune further. Duration distribution unchanged from M-5a defaults.
    # Callers can override by passing config["injury_config"] in the
    # create request (not exposed on the frontend picker yet).
    params = {"sim_config": config.__dict__} if config else {}
    params.setdefault("injury_config", {"rate": 0.018})
    sim = SimulationRun(
        season=season, scope="myleague", team_id=None,
        status="running", seed=seed, parameters=params,
        games_completed=0,
    )
    db.add(sim)
    db.flush()  # get sim.id

    # Cursor starts the day BEFORE the season's ACTUAL first game so the
    # first advance_to() call picks up day 1. Using season_bounds() start
    # was previously ~3 weeks early (Oct 1 vs Oct 21 for a modern season)
    # which forced the user to click Advance many times before anything
    # happened. Query the schedule for min(game_date) instead; fall back
    # to season_bounds when no games exist (shouldn't happen after the
    # schedule-integrity gate passes, but keeps the fallback honest).
    start, _ = season_bounds(season)
    first_game_date = db.execute(
        select(Game.game_date)
        .where(Game.game_date >= start)
        .order_by(Game.game_date.asc())
        .limit(1)
    ).scalar()
    initial_cursor = (first_game_date or start) - timedelta(days=1)

    state_row = MyLeagueState(
        simulation_id=sim.id,
        controlled_team_id=controlled_team_id,
        current_calendar_date=initial_cursor,
    )
    db.add(state_row)
    db.commit()
    db.refresh(sim)
    db.refresh(state_row)
    return sim, state_row


def _load_events(db: Session, myleague_state_id: int) -> List[MyLeagueEventPayload]:
    rows = db.execute(
        select(MyLeagueEvent)
        .where(MyLeagueEvent.myleague_state_id == myleague_state_id)
        .order_by(MyLeagueEvent.applied_at_date.asc(), MyLeagueEvent.id.asc())
    ).scalars().all()
    return [
        MyLeagueEventPayload(
            event_type=e.event_type,
            applied_at_date=e.applied_at_date,
            payload=e.payload_json or {},
        )
        for e in rows
    ]


def load_state(db: Session, simulation_id: int) -> SeasonState:
    """Hydrate SeasonState from the DB."""
    sim = db.get(SimulationRun, simulation_id)
    if not sim or sim.scope != "myleague":
        raise MyLeagueError(f"simulation {simulation_id} is not a myleague run")
    state_row = db.execute(
        select(MyLeagueState).where(MyLeagueState.simulation_id == simulation_id)
    ).scalar_one()
    events = _load_events(db, state_row.id)
    return build_state(
        simulation_id=sim.id,
        season=sim.season,
        root_seed=sim.seed,
        controlled_team_id=state_row.controlled_team_id,
        current_calendar_date=state_row.current_calendar_date,
        events=events,
    )


# ---------------------------------------------------------------------------
# Event append with retroactive-mutation guard
# ---------------------------------------------------------------------------

def _reject_if_retroactive(db: Session, simulation_id: int, applied_at_date: date) -> None:
    """Historical-immutability check. Locked rule: reject any event whose
    applied_at_date is <= the game_date of any already-simulated game in this run.
    Rationale: even if the new event would "legitimately" only apply to unsimulated games
    on that date, the state fold at date D would then show a player as OUT (or on another
    team) while the completed game on D shows otherwise — history+state disagree. Simpler
    to keep the invariant "history is what the fold at completion time produced."
    """
    completed_dates = db.execute(
        select(Game.game_date)
        .join(SimulatedGame, SimulatedGame.game_id == Game.id)
        .where(SimulatedGame.simulation_id == simulation_id)
    ).scalars().all()
    offending = [d for d in completed_dates if d >= applied_at_date]
    if offending:
        raise RetroactiveEventError(
            f"event with applied_at_date={applied_at_date} would affect "
            f"{len(offending)} already-simulated game(s) starting at "
            f"{min(offending)}"
        )


def append_event(
    db: Session,
    *,
    simulation_id: int,
    event_type: str,
    applied_at_date: date,
    payload: dict,
) -> MyLeagueEvent:
    """Insert one event into the log with historical-immutability enforced.

    Rejects any event whose applied_at_date is <= the game_date of any
    already-simulated game in this run. Rationale: an event that would
    have affected a game we've already simulated would silently make
    history mutable — instead we surface a hard error so callers know to
    time-travel is a separate architectural feature (not M-1a).
    """
    if event_type == EVENT_TRADE:
        raise MyLeagueError(
            "TRADE events are validated and committed through append_trade_event, "
            "not the generic event path"
        )
    if event_type not in AVAILABILITY_EVENT_TYPES:
        raise MyLeagueError(f"unknown event_type {event_type!r}")
    sim = db.get(SimulationRun, simulation_id)
    if not sim or sim.scope != "myleague":
        raise MyLeagueError(f"simulation {simulation_id} is not a myleague run")
    state_row = db.execute(
        select(MyLeagueState).where(MyLeagueState.simulation_id == simulation_id)
    ).scalar_one()

    _reject_if_retroactive(db, simulation_id, applied_at_date)

    # --- M-4 availability event constraints -----------------------------
    #
    # Availability events (SET_UNAVAILABLE / SET_AVAILABLE) are the first
    # user-driven MyLeague mutation. Enforce franchise-manager rules here
    # so guarantees hold regardless of caller (route, tests, future
    # features):
    #   (a) team_id + player_id required in the payload
    #   (b) team_id must match controlled_team_id when the run HAS one
    #       (no opponent-team mutation); None = God-mode, any team OK
    #   (c) the player must be rostered on that team for the sim's
    #       season (no phantom-player events)
    # Runs after the retroactive-mutation guard so time-invariance takes
    # precedence over payload validation.
    from app.services.myleague_state import EVENT_SET_AVAILABLE, EVENT_SET_UNAVAILABLE
    if event_type in (EVENT_SET_UNAVAILABLE, EVENT_SET_AVAILABLE):
        team_id = payload.get("team_id")
        player_id = payload.get("player_id")
        if team_id is None or player_id is None:
            raise MyLeagueError(
                f"availability event payload requires team_id + player_id "
                f"(got {payload!r})"
            )
        if (
            state_row.controlled_team_id is not None
            and team_id != state_row.controlled_team_id
        ):
            raise MyLeagueError(
                f"team_id={team_id} does not match controlled_team_id="
                f"{state_row.controlled_team_id}; opponent-team availability "
                f"mutation is not supported"
            )
        from app.models.player_season_stats import PlayerSeasonStats
        # A traded player is rostered where the trade put him on that date, not where the
        # season-stats row says he started.
        overlay = trade_overlay_at_date(
            db, sim.season, load_event_payloads(db, state_row.id), applied_at_date,
        )
        if player_id in overlay.overrides:
            rostered = True if overlay.overrides[player_id] == team_id else None
        else:
            rostered = db.execute(
                select(PlayerSeasonStats.player_id)
                .where(PlayerSeasonStats.player_id == player_id)
                .where(PlayerSeasonStats.team_id == team_id)
                .where(PlayerSeasonStats.season == sim.season)
                .limit(1)
            ).scalar_one_or_none()
        if rostered is None:
            raise MyLeagueError(
                f"player_id={player_id} is not rostered on team_id={team_id} "
                f"for season {sim.season!r}"
            )

    ev = MyLeagueEvent(
        myleague_state_id=state_row.id,
        event_type=event_type,
        applied_at_date=applied_at_date,
        payload_json=payload,
    )
    db.add(ev)
    db.commit()
    db.refresh(ev)
    return ev


def trade_deadline(db: Session, season: str) -> date:
    """Last date a trade may take effect: the season's first game date plus two thirds of the
    schedule's actual date range (whole days, integer arithmetic, so it is deterministic and
    era-agnostic). Computed from the Game rows, never from a hardcoded calendar."""
    start, end = season_bounds(season)
    first, last = db.execute(
        select(func.min(Game.game_date), func.max(Game.game_date))
        .where(Game.game_date >= start, Game.game_date <= end)
    ).one()
    if first is None:
        raise MyLeagueError(f"no schedule found for season {season!r}")
    return first + timedelta(days=(2 * (last - first).days) // 3)


def _base_member_ids(db: Session, season: str, team_id: int) -> set:
    from app.models.player_season_stats import PlayerSeasonStats
    return set(db.execute(
        select(PlayerSeasonStats.player_id)
        .where(PlayerSeasonStats.season == season, PlayerSeasonStats.team_id == team_id)
    ).scalars().all())


def append_trade_event(
    db: Session,
    *,
    simulation_id: int,
    applied_at_date: date,
    payload: dict,
) -> MyLeagueEvent:
    """Validate a TRADE and append it to the log, atomically: every check runs before the
    single insert, so a rejected trade writes nothing. Raises TradeRejected (stable `code`)
    or RetroactiveEventError.

    This is the structural gate only. The CPU's accept/reject decision is a separate step
    that callers run first when a team is controlled; god-mode runs (no controlled team)
    have no CPU check. v1 scope, on purpose and not by omission: no CPU-to-CPU trades, and
    when a team is controlled the trade must involve it.

    Checks, in order: payload shape; unused trade_id; not retroactive; not after the
    deadline; involves the controlled team; no player already traded on that date; every
    player is held by his from_team (validated against the WHOLE history, so a trade that
    would break an already-scheduled later one is refused too); and each of the two teams
    keeps >= MIN_ROSTER_AFTER_TRADE players on the trade date and on every later trade date.
    """
    sim = db.get(SimulationRun, simulation_id)
    if not sim or sim.scope != "myleague":
        raise MyLeagueError(f"simulation {simulation_id} is not a myleague run")
    state_row = db.execute(
        select(MyLeagueState).where(MyLeagueState.simulation_id == simulation_id)
    ).scalar_one()

    try:
        trade_id, moves = parse_trade(payload)
    except MalformedTradeError as e:
        raise TradeRejected(TradeRejected.MALFORMED, str(e))
    canonical = {"trade_id": trade_id, "moves": [
        {"player_id": m.player_id, "from_team_id": m.from_team_id, "to_team_id": m.to_team_id}
        for m in moves
    ]}
    events = load_event_payloads(db, state_row.id)
    prior_trades = [e for e in events if e.event_type == EVENT_TRADE]

    if any(e.payload.get("trade_id") == trade_id for e in prior_trades):
        raise TradeRejected(TradeRejected.DUPLICATE_TRADE_ID, f"trade_id {trade_id!r} is already used")

    _reject_if_retroactive(db, simulation_id, applied_at_date)

    deadline = trade_deadline(db, sim.season)
    if applied_at_date > deadline:
        raise TradeRejected(
            TradeRejected.AFTER_DEADLINE,
            f"trade dated {applied_at_date} is after the trade deadline {deadline}",
        )

    teams = {m.from_team_id for m in moves} | {m.to_team_id for m in moves}
    controlled = state_row.controlled_team_id
    if controlled is not None and controlled not in teams:
        raise TradeRejected(
            TradeRejected.NOT_CONTROLLED_TEAM,
            f"controlled team {controlled} is not part of this trade; trades between other "
            f"teams are not supported",
        )

    moving = {m.player_id for m in moves}
    same_day = {
        m.player_id for e in prior_trades if e.applied_at_date == applied_at_date
        for m in parse_trade(e.payload)[1]
    } & moving
    if same_day:
        raise TradeRejected(
            TradeRejected.SAME_DAY_RETRADE,
            f"player(s) {sorted(same_day)} already traded on {applied_at_date}",
        )

    # Ownership + roster minimum are judged against the full history including this trade.
    all_events = events + [MyLeagueEventPayload(EVENT_TRADE, applied_at_date, canonical)]
    all_pids = {m.player_id for e in all_events if e.event_type == EVENT_TRADE
                for m in parse_trade(e.payload)[1]}
    base = canonical_base_team_of(db, sim.season, all_pids)
    horizon = max(e.applied_at_date for e in all_events)
    try:
        fold_team_overrides(all_events, horizon, base)
    except InconsistentTradeError as e:
        raise TradeRejected(TradeRejected.OWNERSHIP, str(e))

    check_dates = sorted({applied_at_date} | {
        e.applied_at_date for e in prior_trades if e.applied_at_date > applied_at_date
    })
    members = {t: _base_member_ids(db, sim.season, t) for t in teams}
    for d in check_dates:
        overrides = fold_team_overrides(all_events, d, base)
        for t in sorted(teams):
            size = len(members[t] - overrides.keys()) + sum(1 for owner in overrides.values() if owner == t)
            if size < MIN_ROSTER_AFTER_TRADE:
                raise TradeRejected(
                    TradeRejected.ROSTER_MINIMUM,
                    f"team {t} would have {size} players on {d}; the minimum is "
                    f"{MIN_ROSTER_AFTER_TRADE}",
                )

    ev = MyLeagueEvent(
        myleague_state_id=state_row.id,
        event_type=EVENT_TRADE,
        applied_at_date=applied_at_date,
        payload_json=canonical,
    )
    db.add(ev)
    db.commit()
    db.refresh(ev)
    return ev


# ---------------------------------------------------------------------------
# advance_to — the main advance protocol
# ---------------------------------------------------------------------------

def _scheduled_games_between(
    db: Session, season: str, after_date: date, through_date: date,
    already_completed: set,
) -> List[Game]:
    """Games with after_date < game_date <= through_date not yet simulated."""
    start, end = season_bounds(season)
    # Clamp to season window for safety.
    lo = max(after_date, start - timedelta(days=1))
    hi = min(through_date, end)
    rows = db.execute(
        select(Game)
        .where(Game.game_date > lo, Game.game_date <= hi)
        .order_by(Game.game_date.asc(), Game.id.asc())
    ).scalars().all()
    return [g for g in rows if g.id not in already_completed]


def _make_roster_loader(db: Session, season: str, config: SimConfig):
    """Roster loader with M-4 backfill: if events mark N players OUT on a team, load N
    extra players from the pool so the sim still gets `config.roster_depth` active guys —
    matches how real coaches promote bench players when starters are out. Cache is keyed
    by (team_id, out_count) since different games may have different OUT counts (e.g.
    later in the season after more events). Trades add the ownership overlay to the key:
    the same team has a different roster before and after a trade."""
    cache: dict = {}

    def base_roster(team_id: int, out_count: int = 0, overlay=None) -> list:
        key = (team_id, out_count, overlay.key() if overlay else None)
        if key not in cache:
            cache[key] = load_roster(
                db, team_id, season,
                depth=config.roster_depth + out_count,
                pre_negation=config.use_pre_negation_probs,
                overlay=overlay or None,
            )
        return cache[key]

    return base_roster


def _draw_post_game_injuries(
    db: Session, sim: SimulationRun, state_row: MyLeagueState, game: Game,
    result: dict, home_players: list, away_players: list, seed: int,
) -> bool:
    """M-5a post-game injury draws. Rolls a per-player injury probability against the
    players who actually appeared (minutes > 0), using a per-game derived RNG so injuries
    are deterministic and reproducible from the same event log. Writes OUT/recovery events
    and commits. Returns True when new injuries were written (caller must reload events).
    Rate comes from sim.parameters["injury_config"]; rate 0 draws nothing."""
    from app.services.injuries import (
        InjuryConfig, generate_injuries_for_game, write_injury_events,
    )
    stored_injury = (sim.parameters or {}).get("injury_config") or {}
    icfg = InjuryConfig(rate=float(stored_injury.get("rate", 0.0)))
    if icfg.rate <= 0.0:
        return False
    box = result.get("box_score", {})
    home_appeared = [p["id"] for p in home_players if box.get(p["id"], {}).get("min", 0) > 0]
    away_appeared = [p["id"] for p in away_players if box.get(p["id"], {}).get("min", 0) > 0]
    injury_rng = random.Random(seed ^ 0xA11B10CC)
    new_injuries = generate_injuries_for_game(
        injury_rng, icfg, db, sim.season, game.game_date,
        game.home_team_id, game.away_team_id,
        home_appeared, away_appeared,
    )
    for inj in new_injuries:
        write_injury_events(db, state_row.id, inj)
    if new_injuries:
        db.commit()
    return bool(new_injuries)


def _commit_advance(
    db: Session, sim: SimulationRun, state_row: MyLeagueState,
    target_date: date, completed_this_advance: int,
) -> None:
    """Move the cursor (even on a zero-game advance), bump the game counter, and mark the
    run complete once every game in the season window is persisted — the frontend uses that
    to lock the Advance button and shift into final-standings view."""
    db.execute(
        update(MyLeagueState)
        .where(MyLeagueState.id == state_row.id)
        .values(current_calendar_date=target_date, updated_at=datetime.now(timezone.utc))
    )
    if completed_this_advance:
        db.execute(
            update(SimulationRun)
            .where(SimulationRun.id == sim.id)
            .values(games_completed=SimulationRun.games_completed + completed_this_advance)
        )
    db.commit()

    total_games = db.execute(
        select(func.count(Game.id))
        .where(Game.game_date.between(*season_bounds(sim.season)))
    ).scalar()
    persisted_games = db.execute(
        select(func.count(SimulatedGame.id))
        .where(SimulatedGame.simulation_id == sim.id)
    ).scalar()
    if total_games and persisted_games >= total_games:
        db.execute(
            update(SimulationRun)
            .where(SimulationRun.id == sim.id, SimulationRun.status != "complete")
            .values(status="complete", completed_at=datetime.now(timezone.utc))
        )
        db.commit()


def advance_to(
    db: Session,
    *,
    simulation_id: int,
    target_date: date,
    config: Optional[SimConfig] = None,
) -> SeasonState:
    """Advance the run's calendar cursor to target_date, simulating every
    scheduled game in (current_date, target_date].

    Idempotent: calling twice with the same target is a no-op the second
    time. Monotonic: refuses target < current_calendar_date. Off-days
    simply move the cursor without simulating anything.
    """
    sim = db.get(SimulationRun, simulation_id)
    if not sim or sim.scope != "myleague":
        raise MyLeagueError(f"simulation {simulation_id} is not a myleague run")
    state_row = db.execute(
        select(MyLeagueState).where(MyLeagueState.simulation_id == simulation_id)
    ).scalar_one()

    if target_date < state_row.current_calendar_date:
        raise MonotonicTimeError(
            f"target_date={target_date} < current_calendar_date="
            f"{state_row.current_calendar_date}"
        )

    if config is None:
        stored = (sim.parameters or {}).get("sim_config")
        config = SimConfig(**stored) if stored else SimConfig()

    completed_ids = set(db.execute(
        select(SimulatedGame.game_id).where(SimulatedGame.simulation_id == simulation_id)
    ).scalars().all())

    events = _load_events(db, state_row.id)

    games = _scheduled_games_between(
        db, sim.season, state_row.current_calendar_date, target_date, completed_ids,
    )

    base_roster = _make_roster_loader(db, sim.season, config)
    trade_base_cache: dict = {}

    completed_this_advance = 0
    for game in games:
        # Availability and team ownership at THIS game's date (deterministic per game).
        unavailable = apply_events(events, game.game_date)
        overlay = trade_overlay_at_date(db, sim.season, events, game.game_date, trade_base_cache)
        home_out = sum(1 for (t, _p) in unavailable if t == game.home_team_id)
        away_out = sum(1 for (t, _p) in unavailable if t == game.away_team_id)
        home_players = filter_available_players(
            base_roster(game.home_team_id, home_out, overlay), game.home_team_id, unavailable,
        )
        away_players = filter_available_players(
            base_roster(game.away_team_id, away_out, overlay), game.away_team_id, unavailable,
        )
        if len(home_players) < 5 or len(away_players) < 5:
            # Not enough eligible players — skip (surfaces later as a
            # missing game). Alternative would be to error; deferred to a
            # follow-up when injuries/DNP make this common.
            continue

        seed = _game_seed(sim.seed, game.id)
        # Pass unavailable player ids so simulate_game's inner reload
        # (triggered when use_availability is on and the passed roster
        # is shorter than depth) doesn't silently re-include players
        # who are OUT per MyLeague events. Without this, marking a
        # player OUT had no effect on games where reload triggered.
        unavailable_ids = {pid for (_tid, pid) in unavailable}
        result = simulate_game(
            home_players, away_players, seed=seed, season=sim.season,
            config=config, db=db,
            home_team_id=game.home_team_id, away_team_id=game.away_team_id,
            unavailable_player_ids=unavailable_ids,
            roster_overlay=overlay or None,
        )
        _persist_game(db, simulation_id, game, result, home_players, away_players)
        completed_this_advance += 1

        if _draw_post_game_injuries(
            db, sim, state_row, game, result, home_players, away_players, seed,
        ):
            # Reload events so the NEXT game in this advance sees the fresh
            # injury OUT events. Without this, injuries from game N wouldn't
            # affect games N+1 in the same advance batch.
            events = _load_events(db, state_row.id)

    _commit_advance(db, sim, state_row, target_date, completed_this_advance)
    return load_state(db, simulation_id)
