import sqlite3
import datetime
import os
import sys
import threading
import config

def get_db_path():
    if getattr(sys, 'frozen', False):
        base_dir = os.path.dirname(sys.executable)
    else:
        base_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, "library.db")

DB_PATH = get_db_path()

# --- Connection reuse (hard-drive friendly) -------------------------------------------
# Every function here used to open a brand-new connection to library.db and close it again.
# On a hard drive each open is a file open + header/page read, and it happened dozens of
# times per second during some animations. Now each THREAD keeps one open connection and
# reuses it (SQLite connections can't be shared between threads; the launcher uses a few:
# the UI, the game-session watcher, art fetching). Nothing about durability changes: every
# write still commits immediately, so no transaction is ever left open between calls.
_local = threading.local()

def _conn():
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(DB_PATH)
        _local.conn = conn
    return conn

def _write(sql, params=()):
    """Runs one write statement and commits it. Returns the cursor (for lastrowid)."""
    conn = _conn()
    try:
        cursor = conn.execute(sql, params)
        conn.commit()
        return cursor
    except Exception:
        conn.rollback()
        raise

def _read_all(sql, params=()):
    return _conn().execute(sql, params).fetchall()

def init_db():
    conn = _conn()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS games (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            exe_path TEXT,
            save_path TEXT,
            last_played TEXT,
            total_minutes INTEGER DEFAULT 0,
            launch_args TEXT DEFAULT '',
            archived INTEGER DEFAULT 0
        )
    """)
    # Migration for libraries created before launch arguments existed: add the column
    # only if it's missing. Existing rows (and their playtime stats) are untouched.
    cursor.execute("PRAGMA table_info(games)")
    existing_columns = [row[1] for row in cursor.fetchall()]
    if "launch_args" not in existing_columns:
        cursor.execute("ALTER TABLE games ADD COLUMN launch_args TEXT DEFAULT ''")
    # Migration for libraries created before "ghost" (archived) games existed. Existing rows
    # all get archived = 0, i.e. they stay ordinary installed games - nothing is touched.
    if "archived" not in existing_columns:
        cursor.execute("ALTER TABLE games ADD COLUMN archived INTEGER DEFAULT 0")
    conn.commit()

def add_game_to_db(name, exe_path, save_path, launch_args=""):
    cursor = _write(
        "INSERT INTO games (name, exe_path, save_path, launch_args) VALUES (?, ?, ?, ?)",
        (name, exe_path, save_path, launch_args or "")
    )
    return cursor.lastrowid

def get_all_games():
    """Installed (non-ghost) games only. Keeps the same 6-column tuple shape main.py
    unpacks everywhere, and because ghosts are filtered out HERE, the carousel, arrow
    keys, recent-games view and launching all ignore ghosts automatically."""
    return _read_all(
        "SELECT id, name, exe_path, save_path, last_played, total_minutes FROM games "
        "WHERE COALESCE(archived, 0) = 0"
    )

def get_archived_games():
    """Ghost games only (removed from the library but remembered), same 6-column shape."""
    return _read_all(
        "SELECT id, name, exe_path, save_path, last_played, total_minutes FROM games "
        "WHERE COALESCE(archived, 0) = 1 ORDER BY id"
    )

def get_every_game():
    """Installed games AND ghosts, with a 7th column (archived, 0/1). Used by backup/restore
    so a ghost's memory is written into every .rpbackup."""
    return _read_all(
        "SELECT id, name, exe_path, save_path, last_played, total_minutes, COALESCE(archived, 0) FROM games"
    )

def archive_game(game_id):
    """Turns a game into a ghost. The row (name, stats, paths, launch args) is kept as-is."""
    _write("UPDATE games SET archived = 1 WHERE id = ?", (game_id,))

def relink_game(game_id, exe_path):
    """Brings a ghost back as a normal installed game pointing at a new exe. Playtime,
    last played, save path and launch args are untouched."""
    _write(
        "UPDATE games SET exe_path = ?, archived = 0 WHERE id = ?",
        (exe_path, game_id)
    )

def add_archived_game(name, last_played, total_minutes):
    """Creates a ghost directly (used when restoring a backup that has a game this
    library doesn't know yet). No exe/save path - those are machine-specific."""
    cursor = _write(
        "INSERT INTO games (name, exe_path, save_path, last_played, total_minutes, archived) "
        "VALUES (?, '', '', ?, ?, 1)",
        (name, last_played, total_minutes or 0)
    )
    return cursor.lastrowid

def get_launch_args(game_id):
    """Returns the launch-arguments string for one game ('' if none). Kept separate from
    get_all_games() on purpose so that function's 6-column tuple shape (unpacked in many
    places in main.py) never changes."""
    row = _conn().execute("SELECT launch_args FROM games WHERE id = ?", (game_id,)).fetchone()
    if row is None or row[0] is None:
        return ""
    return row[0]

def set_launch_args(game_id, launch_args):
    _write(
        "UPDATE games SET launch_args = ? WHERE id = ?",
        ((launch_args or "").strip(), game_id)
    )

def update_game(game_id, name, exe_path, save_path):
    _write(
        "UPDATE games SET name = ?, exe_path = ?, save_path = ? WHERE id = ?",
        (name, exe_path, save_path, game_id)
    )

def delete_game(game_id):
    _write("DELETE FROM games WHERE id = ?", (game_id,))

def record_session(game_id, minutes_played):
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _write(
        "UPDATE games SET last_played = ?, total_minutes = total_minutes + ? WHERE id = ?",
        (now_str, minutes_played, game_id)
    )

def merge_restored_stats(game_id, backup_last_played, backup_total_minutes):
    """Non-destructively folds a backed-up game's stats into its current row, matching
    the app's never-clobber-existing-progress rule elsewhere: total_minutes takes
    whichever of the two is higher (a restore can never make your playtime go DOWN),
    and last_played takes whichever timestamp is more recent (falling back to the
    backup's value only if this game has never been played locally yet)."""
    conn = _conn()
    row = conn.execute("SELECT last_played, total_minutes FROM games WHERE id = ?", (game_id,)).fetchone()
    if row is None:
        return

    current_last_played, current_total_minutes = row
    new_total = max(current_total_minutes or 0, backup_total_minutes or 0)

    new_last_played = current_last_played
    if backup_last_played:
        if not current_last_played:
            new_last_played = backup_last_played
        else:
            try:
                cur_dt = datetime.datetime.strptime(current_last_played, "%Y-%m-%d %H:%M:%S")
                bak_dt = datetime.datetime.strptime(backup_last_played, "%Y-%m-%d %H:%M:%S")
                if bak_dt > cur_dt:
                    new_last_played = backup_last_played
            except ValueError:
                pass

    _write(
        "UPDATE games SET last_played = ?, total_minutes = ? WHERE id = ?",
        (new_last_played, new_total, game_id)
    )
