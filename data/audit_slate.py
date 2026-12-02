"""
skyh00k — audit_slate
=====================
Grades a past slate against what actually happened. The evidence engine:
run it every morning after games settle.

Run from the data folder:
    python audit_slate.py                     # yesterday's WNBA slate
    python audit_slate.py --date 2026-08-12
    python audit_slate.py --league nba --date 2026-10-28

Reads:  slates/slate_{league}_{date}.json  (archived by build_slate.py;
        falls back to ../app/public/slate.json if its date matches)
Writes: audit_log.csv  (append-only, one row per graded game)
Prints: per-game grades + running totals across the whole log.
"""

import argparse
import datetime as dt
import json
import os
import sys
import time
import warnings

warnings.filterwarnings("ignore", category=DeprecationWarning)

import pandas as pd

# Windows consoles/pipes default to cp1252, which can't encode marks like
# the HIT check — the model's FIRST hit (2026-10-23) crashed the audit here.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

try:
    from nba_api.stats.endpoints import playbyplayv3
except ImportError:
    sys.exit("Missing dependency. Run:  pip install nba_api pandas")

CACHE_DIR = "cache"
LOG_PATH = "audit_log.csv"
BOOKS_DIR = "books"   # dated book-board snapshots build_slate captures
DK_PATH = os.path.join("..", "app", "public", "dk.json")
SLEEP_SECONDS = 0.8
TIMEOUT = 75
RETRIES = 3

# Canonical audit_log columns. The last three are the market half added once
# book capture went live; a pre-book log is upgraded in place on the next run.
LOG_COLUMNS = [
    "date", "league", "game_id", "matchup",
    "pick_name", "pick_player_id", "pick_fair", "pick_share", "book_odds",
    "actual_name", "actual_player_id", "actual_team", "hit", "actual_board_rank",
    "actual_book_odds", "actual_book_rank", "book_board_size",
]


def _implied(odds):
    """American odds string -> implied probability, or None if unparseable."""
    try:
        v = float(str(odds).replace("+", "").strip())
    except (ValueError, TypeError):
        return None
    return 100 / (v + 100) if v >= 0 else abs(v) / (abs(v) + 100)


def load_book_board(league, date_str):
    """{game_id: {personId:int -> odds:str}} for one date — the opening book
    board, from the dated snapshot build_slate archived, or (fallback) the live
    dk.json when its own date matches. {} if neither exists. The market half of
    each graded game, used to attach the pick's price (CLV) and the actual
    scorer's price + book rank (coverage)."""
    src = os.path.join(BOOKS_DIR, f"book_{league}_{date_str}.json")
    if not os.path.exists(src):
        src = DK_PATH   # fall back to a still-current live snapshot
    try:
        d = json.load(open(src, encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if str(d.get("date")) != str(date_str):
        return {}
    out = {}
    for gid, board in (d.get("games") or {}).items():
        try:
            out[str(gid)] = {int(pid): str(o) for pid, o in board.items()}
        except (ValueError, TypeError):
            continue
    return out


def book_rank(board, pid):
    """1-based rank of pid on a book board by implied prob (shortest price = 1),
    or None if the book didn't list the player."""
    probs = [(p, _implied(o)) for p, o in board.items()]
    probs = sorted(((p, x) for p, x in probs if x is not None),
                   key=lambda t: -t[1])
    order = [p for p, _ in probs]
    return order.index(pid) + 1 if pid in order else None


def with_retry(label, fn):
    for attempt in range(1, RETRIES + 1):
        try:
            return fn()
        except Exception as e:
            if attempt == RETRIES:
                raise
            wait = 20 * attempt
            print(f"  ! {label} attempt {attempt} failed ({e.__class__.__name__}); "
                  f"retrying in {wait}s...")
            time.sleep(wait)


def get_pbp(game_id):
    cache_path = os.path.join(CACHE_DIR, f"pbp3_{game_id}.csv")
    if os.path.exists(cache_path):
        return pd.read_csv(cache_path)
    try:
        pbp = with_retry(f"pbp {game_id}", lambda: playbyplayv3.PlayByPlayV3(
            game_id=game_id, timeout=TIMEOUT).get_data_frames()[0])
    except Exception as e:
        print(f"  ! pbp fetch failed for {game_id}: {e}")
        return None
    if pbp.empty:
        return None
    pbp.to_csv(cache_path, index=False)
    time.sleep(SLEEP_SECONDS)
    return pbp


def first_basket(pbp):
    """Actual first POINT of the game (made FG or made free throw), matching
    DK's '1st Points Scorer' market. Rows graded before 2026-10-24 used
    first made FG only."""
    p1 = pbp[pbp["period"] == 1]
    is_fg_made = (p1["isFieldGoal"] == 1) & (p1["shotResult"].astype(str) == "Made")
    is_ft_made = (p1["actionType"].astype(str) == "Free Throw") & \
                 ~p1["description"].astype(str).str.upper().str.startswith("MISS")
    made = p1[(is_fg_made | is_ft_made) & p1["playerName"].notna()]
    if made.empty:
        return None
    fb = made.iloc[0]
    return {
        "personId": int(fb["personId"]),
        "name": str(fb["playerNameI"]).split(". ")[-1],
        "nameI": fb["playerNameI"],
        "team": fb["teamTricode"],
    }


def load_slate(league, date_str):
    archive = os.path.join("slates", f"slate_{league}_{date_str}.json")
    if os.path.exists(archive):
        return json.load(open(archive, encoding="utf-8"))
    live = os.path.join("..", "app", "public", "slate.json")
    if os.path.exists(live):
        slate = json.load(open(live, encoding="utf-8"))
        if slate.get("date") == date_str and slate.get("league") == league:
            return slate
    return None


def publish_audit_json(log):
    """Publish a compact settled-history file the app's LOG tab reads (mirrors
    how build_slate.py publishes slate.json). Keyed by game_id so ANY logged
    line can be settled against the actual first scorer, not just the model's
    top pick. Generated locally on a residential IP — same as slate.json."""
    out_path = os.path.join("..", "app", "public", "audit.json")
    def _s(v):   # non-empty string or None
        return str(v) if (pd.notna(v) and str(v).strip() != "") else None

    def _i(v):   # int or None
        return int(float(v)) if (pd.notna(v) and str(v).strip() != "") else None

    games = {}
    for _, r in log.iterrows():
        rank = r.get("actual_board_rank")
        has_rank = pd.notna(rank) and str(rank).strip() != ""
        games[str(r["game_id"])] = {
            "date": str(r["date"]),
            "league": str(r["league"]),
            "matchup": str(r["matchup"]),
            "actualPlayerId": int(r["actual_player_id"]),
            "actualName": str(r["actual_name"]),
            "actualTeam": str(r["actual_team"]),
            "pickPlayerId": int(r["pick_player_id"]),
            "pickName": str(r["pick_name"]),
            "pickHit": int(r["hit"]),
            "actualBoardRank": int(rank) if has_rank else None,
            # market half (None until book capture began logging this date)
            "pickBookOdds": _s(r.get("book_odds")),
            "actualBookOdds": _s(r.get("actual_book_odds")),
            "actualBookRank": _i(r.get("actual_book_rank")),
        }
    payload = {
        "generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "games": games,
    }
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=1)
    print(f"Published {len(games)} game(s) -> {out_path}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--league", default="wnba", choices=["nba", "wnba"])
    ap.add_argument("--date", default=None, help="YYYY-MM-DD (default: yesterday ET)")
    args = ap.parse_args()

    et_now = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=4)
    date_str = args.date or (et_now.date() - dt.timedelta(days=1)).isoformat()

    slate = load_slate(args.league, date_str)
    if slate is None:
        sys.exit(f"No archived slate found for {args.league} {date_str}.\n"
                 f"(build_slate.py archives to slates/ from v0.4 on — for older "
                 f"dates, pass --date matching the live slate.json)")

    already = set()
    if os.path.exists(LOG_PATH):
        prev = pd.read_csv(LOG_PATH, dtype={"game_id": str})
        already = set(prev["game_id"])

    book_boards = load_book_board(args.league, date_str)
    if book_boards:
        n_prices = sum(len(b) for b in book_boards.values())
        print(f"Book board snapshot: {len(book_boards)} game(s), {n_prices} price(s) "
              f"— attaching CLV + coverage.")

    rows = []
    print(f"Auditing {args.league.upper()} {date_str} — {len(slate['games'])} game(s)\n")
    for g in slate["games"]:
        gid = str(g["id"])
        if gid in already:
            print(f"  {g['away']['tri']} @ {g['home']['tri']}: already graded, skipping")
            continue
        pbp = get_pbp(gid)
        if pbp is None:
            print(f"  {g['away']['tri']} @ {g['home']['tri']}: no play-by-play yet "
                  f"(game not final?) — run again later")
            continue
        actual = first_basket(pbp)
        if actual is None:
            print(f"  {g['away']['tri']} @ {g['home']['tri']}: could not extract first basket")
            continue

        pick = g["topPick"]
        hit = int(actual["personId"] == pick["playerId"])
        # Rank the actual scorer by the model's own board order (the emitted
        # "rank", = composite-score order since v0.15). Falling back to first-shot
        # share only for pre-v0.15 archives that never emitted a rank. This keeps
        # actual_board_rank — which feeds the fair-odds calibration — consistent
        # with what the board actually displayed.
        roster = g["rosters"]["home"] + g["rosters"]["away"]
        ranked = sorted(roster, key=lambda r: (
            r["rank"] if r.get("rank") is not None else 1e9, -(r.get("share") or 0)))
        actual_rank = next((i + 1 for i, r in enumerate(ranked)
                            if r["playerId"] == actual["personId"]), None)

        # Market half: the book's opening price on our pick (CLV) and on the
        # actual first scorer + where it ranked them (did the book cover whom
        # the model missed?). Blank when no board was captured for this date.
        board = book_boards.get(gid, {})
        pick_book = board.get(pick["playerId"], "")
        actual_book = board.get(actual["personId"], "")
        actual_book_rank = book_rank(board, actual["personId"]) if board else None

        mark = "HIT ✔" if hit else "miss"
        book_note = ""
        if board:
            book_note = (f" | book: actual {actual_book or 'not listed'}"
                         + (f" (book rank {actual_book_rank})" if actual_book_rank else ""))
        print(f"  {g['away']['tri']} @ {g['home']['tri']}: pick {pick['name']} "
              f"(fair {pick['fairOdds']}) | actual {actual['nameI']} ({actual['team']}) "
              f"-> {mark}" + (f" (actual was board rank {actual_rank})" if actual_rank else
                              " (actual not on board)") + book_note)

        rows.append({
            "date": date_str, "league": args.league, "game_id": gid,
            "matchup": f"{g['away']['tri']}@{g['home']['tri']}",
            "pick_name": pick["name"], "pick_player_id": pick["playerId"],
            "pick_fair": pick["fairOdds"], "pick_share": pick["share"],
            "book_odds": pick.get("bookOdds") or pick_book or "",
            "actual_name": actual["nameI"], "actual_player_id": actual["personId"],
            "actual_team": actual["team"], "hit": hit,
            "actual_board_rank": actual_rank if actual_rank else "",
            "actual_book_odds": actual_book or "",
            "actual_book_rank": actual_book_rank if actual_book_rank else "",
            "book_board_size": len(board) if board else "",
        })

    if rows:
        df = pd.DataFrame(rows)[LOG_COLUMNS]
        # One-time schema upgrade: a pre-book log is missing the three market
        # columns, so rewrite it once with blanks before appending (plain append
        # would misalign the new columns against the old header).
        if os.path.exists(LOG_PATH):
            old = pd.read_csv(LOG_PATH, dtype={"game_id": str, "book_odds": str,
                                               "actual_book_odds": str, "pick_fair": str})
            if list(old.columns) != LOG_COLUMNS:
                for c in LOG_COLUMNS:
                    if c not in old.columns:
                        old[c] = ""
                old[LOG_COLUMNS].to_csv(LOG_PATH, index=False)
                print("Upgraded audit_log.csv schema (added book columns).")
        header = not os.path.exists(LOG_PATH)
        df.to_csv(LOG_PATH, mode="a", header=header, index=False)
        print(f"\nAppended {len(rows)} row(s) -> {LOG_PATH}")

    if os.path.exists(LOG_PATH):
        log = pd.read_csv(LOG_PATH, dtype={"game_id": str, "book_odds": str,
                                           "actual_book_odds": str, "pick_fair": str})
        n, hits = len(log), int(log["hit"].sum())
        on_board = log["actual_board_rank"].notna() & (log["actual_board_rank"] != "")
        print("\n" + "=" * 52)
        print(f"RUNNING AUDIT — {n} graded picks")
        print(f"  Top-pick hit rate:        {hits}/{n}  ({hits/n:.1%})")
        print(f"  Actual scorer on board:   {int(on_board.sum())}/{n}  "
              f"({on_board.mean():.1%})")
        implied = pd.to_numeric(log["pick_fair"].astype(str).str.replace("+", ""),
                                errors="coerce")
        implied = (100 / (implied + 100)).dropna()
        if len(implied):
            print(f"  Model's own expectation:  {implied.mean():.1%} per pick")
        # book-coverage diagnostic, once any book boards have been captured
        if "book_board_size" in log.columns:
            have = log["book_board_size"].astype(str).str.strip()
            have_book = (have != "") & (have.str.lower() != "nan")
            nb = int(have_book.sum())
            if nb:
                ab = log.loc[have_book, "actual_book_rank"].astype(str).str.strip()
                on_book = int(((ab != "") & (ab.str.lower() != "nan")).sum())
                print(f"  Book boards captured:     {nb}/{n} games")
                print(f"  Actual scorer on book:    {on_book}/{nb}  "
                      f"({on_book / nb:.1%} — vs model on-board above)")
        print("=" * 52)
        print("Judge nothing before ~50 picks — variance owns small samples.")
        publish_audit_json(log)
        # refresh the rank -> fair-odds calibration off the freshly graded log
        # (build_slate reads data/calibration.json on its next run tonight)
        try:
            from calibration import build_calibration
            tbl = build_calibration(LOG_PATH, "calibration.json")
            for lg, t in tbl.items():
                print(f"  calibration[{lg}]: n={t['n']} rank-1 "
                      f"{t['ranks']['1'] * 100:.1f}% coverage {t['coverage'] * 100:.0f}%")
        except Exception as e:
            print(f"  calibration skipped ({e.__class__.__name__}: {e})")


if __name__ == "__main__":
    main()
