"""Raw data fetch with local parquet cache.

Ports the source-access logic of the old app's data_utils.py
(_load_player_week_year_with_fallback). All network access lives here so a
future nflverse library switch touches only this module.
"""
import time

import pandas as pd

from .config import RAW_CACHE_DIR, SEASONS


def _retry(fn, *, label: str, attempts: int = 3, base_delay: float = 5.0):
    """Run fn() with retries (same helper as predictive_model/fetch.py).

    nflverse release downloads occasionally drop mid-transfer. Without a retry,
    a transient blip on the newest season lands in the "not published yet"
    skip branch below and the season silently vanishes from the export.
    Re-raises the last error once attempts are exhausted.
    """
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as e:
            if attempt == attempts:
                raise
            delay = base_delay * attempt
            print(f"WARNING: {label} failed (attempt {attempt}/{attempts}): {e} -- retrying in {delay:.0f}s")
            time.sleep(delay)


def _cache_path(name: str):
    RAW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return RAW_CACHE_DIR / f"{name}.parquet"


def _normalize_weekly(df: pd.DataFrame) -> pd.DataFrame:
    """Schema drift fixes applied to every weekly frame (fresh or cached).

    nflreadpy renamed nfl_data_py's `interceptions` (INTs thrown) to
    `passing_interceptions`; without the rename every turnover-derived column
    (turnovers, turnover_margin, int_per_attempt + their ranks) is null for
    nflreadpy-sourced seasons.
    """
    if "interceptions" not in df.columns and "passing_interceptions" in df.columns:
        df = df.rename(columns={"passing_interceptions": "interceptions"})
    return df


def _load_player_week_year_with_fallback(year: int) -> pd.DataFrame:
    """Verbatim port of data_utils.py:_load_player_week_year_with_fallback."""
    import nfl_data_py as nfl
    try:
        df = nfl.import_weekly_data([year], downcast=True)
        print(f"loaded weekly {year} via nfl_data_py")
        if "team" not in df.columns and "recent_team" in df.columns:
            df = df.rename(columns={"recent_team": "team"})
        df["source"] = "nfl_data_py"
        return df
    except Exception as e1:
        print(f"nfl_data_py failed for {year}: {e1}")
        import nflreadpy as nr
        ps = nr.load_player_stats([year])
        df = ps.to_pandas()
        if "team" not in df.columns and "recent_team" in df.columns:
            df = df.rename(columns={"recent_team": "team"})
        if "opponent_team" not in df.columns:
            if "opponent" in df.columns:
                df = df.rename(columns={"opponent": "opponent_team"})
            elif "opp" in df.columns:
                df = df.rename(columns={"opp": "opponent_team"})
        if "season_type" not in df.columns and "game_type" in df.columns:
            df = df.rename(columns={"game_type": "season_type"})
        # Newer nflreadpy schemas ship schedule-owned columns (game_id, gameday,
        # game_type); drop them so the schedule merge in transform.py stays the
        # single source of those fields (matches original nfl_data_py schema).
        df = df.drop(columns=[c for c in ("game_id", "gameday", "game_type") if c in df.columns])
        df = _normalize_weekly(df)
        df["source"] = "nflreadpy"
        print(f"fallback succeeded for {year} via nflreadpy")
        return df


def fetch_weekly(years=None, refresh=False) -> pd.DataFrame:
    """Player-week raw data for all seasons, cached per year."""
    years = years or SEASONS
    frames = []
    for year in years:
        path = _cache_path(f"weekly_{year}")
        if path.exists() and not refresh:
            frames.append(_normalize_weekly(pd.read_parquet(path)))
            continue
        try:
            df = _retry(lambda: _load_player_week_year_with_fallback(year), label=f"weekly {year}")
        except Exception as e:
            # Early September: the newest season may not be published yet.
            # Skip it with a warning; any other season failing is fatal.
            if year == max(years):
                print(f"WARNING: no data for newest season {year} yet, skipping ({e})")
                continue
            raise
        df.to_parquet(path, index=False)
        frames.append(df)
    return pd.concat(frames, ignore_index=True)


# nfl_data_py.import_schedules() reads http://www.habitatring.com/games.csv,
# which started 404ing (Dec 2026). That file was always a mirror of nflverse's
# nfldata games.csv, so read the same CSV from nflverse directly, with the same
# pandas.read_csv call so dtypes/values match the old path exactly. The
# nflverse-data release copy is identical except it writes "0" for "-0".
SCHEDULE_URLS = (
    "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv",
    "https://github.com/nflverse/nflverse-data/releases/download/schedules/games.csv",
)


def _load_all_schedules() -> pd.DataFrame:
    """Full games.csv (all seasons) -- drop-in for nfl_data_py.import_schedules."""
    last_err = None
    for url in SCHEDULE_URLS:
        try:
            return pd.read_csv(url)
        except Exception as e:
            print(f"WARNING: schedule source {url} failed: {e}")
            last_err = e
    raise last_err


def fetch_schedules(years=None, refresh=False) -> pd.DataFrame:
    """Schedule rows (played + future/unplayed), cached per year.

    Per-year caching (like fetch_weekly) so a new season's schedule is picked
    up automatically the moment SEASONS rolls forward (see config.py's August
    cutover), without needing --refresh to bust a stale multi-year blob.
    """
    years = years or SEASONS
    all_games = None  # one download of games.csv covers every year
    frames = []
    for year in years:
        path = _cache_path(f"schedules_{year}")
        if path.exists() and not refresh:
            frames.append(pd.read_parquet(path))
            continue
        try:
            if all_games is None:
                all_games = _retry(_load_all_schedules, label="schedules")
            df = all_games[all_games["season"] == year]
            if df.empty:
                raise ValueError(f"no schedule rows for {year}")
        except Exception as e:
            # New season's schedule may not be published yet right at the
            # August cutover. Skip it with a warning; any other year failing
            # is fatal.
            if year == max(years):
                print(f"WARNING: no schedule for newest season {year} yet, skipping ({e})")
                continue
            raise
        df.to_parquet(path, index=False)
        frames.append(df)
    return pd.concat(frames, ignore_index=True)


def _load_team_desc() -> pd.DataFrame:
    """nfl_data_py.import_team_desc, with nflverse mirrors of the same CSV as fallback."""
    import nfl_data_py as nfl
    try:
        return nfl.import_team_desc()
    except Exception as e:
        print(f"WARNING: nfl_data_py team_desc failed: {e} -- trying mirrors")
    last_err = None
    for url in (
        "https://raw.githubusercontent.com/nflverse/nflfastR-data/master/teams_colors_logos.csv",
        "https://github.com/nflverse/nflverse-data/releases/download/teams/teams_colors_logos.csv",
    ):
        try:
            return pd.read_csv(url)
        except Exception as e:
            print(f"WARNING: team_desc source {url} failed: {e}")
            last_err = e
    raise last_err


def fetch_team_desc(refresh=False) -> pd.DataFrame:
    path = _cache_path("team_desc")
    if path.exists() and not refresh:
        return pd.read_parquet(path)
    df = _retry(_load_team_desc, label="team_desc")
    df.to_parquet(path, index=False)
    return df
