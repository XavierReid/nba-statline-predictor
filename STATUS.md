# STATUS — read this first (refreshed at the end of every session)

**Last updated:** 2026-11-27 · **Branch:** main

## The goal
Make a brand-new season (2026-27) playable from day one, and keep old simulations reproducible.
The sim needs a full player stat line for each player; today a fresh season loads **zero players**.

## Done
- Trade-value work: finished, result was a narrow fail. **Parked**, nothing wired in.
- Rating test plan (`RATING_BACKTEST_PROTOCOL.md`, Amendments 1-3) and design (`DESIGN_2026_27_ROSTERS_AND_RATINGS.md`, Revision 3).
- Leak-proof test tools: as-of reader + canary (passes all 12 seasons), coverage report, error-size estimate (MDE ~8-10%).
- Test arms built and checked on season 2021-22: P (predicted), D (no player profile), O_r (real lines, P's minutes), E (today's behavior), O (unchanged).

- Hard lock on locked seasons (guard + hook); you open it with `scripts/open-locked-set`.
- Field trace: P supplies every field the sim reads that the real-data arm supplies.
- First P vs D vs O_r vs O comparison, 2021-22, 10 seeds each (`results/e2e/compare_2021-22.json`): carry-forward (P) closes about half of the gap between no-profile (D) and real lines on team standing order and scoring; weak on playing time. Repeated on 2016-17 and 2018-19: same pattern (P recovers ~0.6-0.9 of the D-to-real-lines gap on standings order, scoring, rebounds, assists).

## Step 3a (2026-11-19)
- Migration m3a1 applied to production (4 new tables, seal triggers). Snapshot 2 (2026-27, pulled 2026-11-19, 525 players, all named, unsealed); m3a2 adds player_bio.full_name.
- Step 2 safety fix shipped (7aa69fd). 3a accepted 2026-11-19: snapshot 2 SEALED (known gaps: no weight for players 1642377 Jaylen Wells, 1642449 Tolu Smith). Backup deleted.

## CURRENT: project audit (2026-11-27)
Plan approved: `docs/audit/AUDIT_2026-11.md`. Read-only, report first. **Next: audit session 1** (docs, rules, memory, scratch). Step 3b is paused until the audit's fix batches land.

## Step 3b approved (2026-11-27), NOT started (paused for audit)
Design: `DESIGN_3B_PLAYABLE_2026_27.md`. Approved:
1. Schedule = real NBA feed (`stats.nba.com/stats/scheduleleaguev2`, 1,200 games, 80/team) + 30 generated fill-in games (2/team, labeled, mid-Dec).
2. Preseason baseline may read 2025-26 as input (production use only; no accuracy testing on it).
3. Rookie/no-history placeholder = replacement-level line (position avg of 8-15 MPG players last season), ~12 MPG, flagged.
4. Minimal rating set in 3b = existing `seed_player_attributes` recipe on forecast lines, percentiles vs last season's qualified pool; labels/history in 3d.
**Next step:** 3b-1 (tables + baseline generator, demo prints, no sim). Rehearse migration on scratch DB first.
Note: the lock hook blocks ad-hoc SQL naming 2025-26; the generator must run as app code.

## Next (in order)
1. Minutes models M1/M2 tried on dev seasons: no better than last-year's minutes (about -1% error, not significant), so the baseline stays. 14-16% of real minutes are played by players missing from the projected roster; M3 (rookie fill-in by draft bucket) built and tested on 3 dev seasons: roster coverage of real minutes 85% -> 95%, standings order slightly better (+0.02 to +0.07) but established players' scoring/minutes error gets worse (rookies take minutes). M3b (first-round picks only) also tested: standings +0.00 to +0.05 vs carry-forward (within noise), established players still slightly worse. Neither clears the bar; carry-forward stays the placeholder.
2. Then fancier prediction methods, fitted on dev seasons only.
3. Only then: fancier prediction methods. Nothing in production until you approve the schema/migration plan.

## Decisions made (2026-11-18)
- Ratings are a readable view of the stat line (stat line drives the sim); hand overrides win, marked, per save only.
- MyLeague ratings update after each game day from the league's own simulated games; real-world daily sync comes later.
- Roster source: pull current rosters from the NBA (VERIFIED 2026-11-19: 525 players, bio fields incl. height/weight/birth date work), with a roster editor. No offseason progression yet.
- Rookie profile test (draft slot, age, size) approved.

## Waiting on you
- Approve `PLAN_FOUNDATION_PLAIN.md` (Step 1 plan). Step 2 safety fix applied 2026-11-19, awaiting your UAT.
- Schema/migration plan approval (before any production change).
- Whether to fix the silent "empty season finishes as complete" behavior (production change, not done).

## Rules in force
- **Locked seasons 2022-23 to 2025-26 stay closed** until the method and constants are frozen and committed.
- The sim engine (`app/`) is not modified without your approval.
- Handy: `scripts/vrun <database> <module>` runs a module against a database.
