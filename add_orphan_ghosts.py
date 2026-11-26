"""
add_orphan_ghosts.py - ONE-TIME helper for Respawn Point.

Scans your save-backup folder (config.BACKUPS_ROOT, the folders named like
"9_Dark-Souls-III") and adds a GHOST for every save folder whose game is no longer
in your library, so those saves and games are remembered and end up in every
future .rpbackup.

How to use:
  1. Close Respawn Point.
  2. Put this file in the same folder as main.py (G:\\Game Library Launcher\\).
  3. Run:  python add_orphan_ghosts.py
  4. It shows exactly what it found and asks before changing anything.

Safety:
  - Your save folders are only READ - nothing in them is moved, copied or deleted.
  - library.db is copied to a timestamped .bak file before anything is written.
  - Each ghost keeps the SAME id as its folder, so the existing save folder is used
    as-is (no copying). Only new rows are added; existing games are never touched.
  - If two folders belong to the same game (e.g. two "Dark-Souls-III" folders), only
    the one with the most recently changed files becomes the ghost; the other is
    left untouched on disk and reported, so nothing is lost.
"""
import os
import re
import sys
import shutil
import sqlite3
import datetime

import config
import database as db
import helpers


def newest_mtime(folder):
    """Most recent file modification time anywhere under folder (0 if it has no files)."""
    newest = 0
    for root, _, files in os.walk(folder):
        for f in files:
            try:
                newest = max(newest, os.path.getmtime(os.path.join(root, f)))
            except OSError:
                pass
    return newest


def file_count(folder):
    return sum(len(files) for _, _, files in os.walk(folder))


def main():
    root = config.BACKUPS_ROOT
    print(f"Scanning save backups in: {root}")
    if not os.path.isdir(root):
        print("That folder doesn't exist - nothing to do. (Run this from the launcher's folder.)")
        return

    db.init_db()  # makes sure the 'archived' column exists
    known = db.get_every_game()
    known_ids = {g[0] for g in known}
    known_keys = {helpers.sanitize_name(g[1]).lower() for g in known}

    # ---- find orphan folders: "<id>_<name>" whose id is not in the library ----
    orphans = []      # (id, display_name, folder_path, backup_dir)
    notes = []        # things we skipped, to report
    for entry in sorted(os.listdir(root)):
        m = re.match(r"^(\d+)_(.+)$", entry)
        folder = os.path.join(root, entry)
        if not m or not os.path.isdir(folder):
            continue
        game_id, suffix = int(m.group(1)), m.group(2)
        if game_id in known_ids:
            continue  # belongs to a game that's already in the library (installed or ghost)
        backup_dir = os.path.join(folder, "backup")
        if not os.path.isdir(backup_dir) or file_count(backup_dir) == 0:
            notes.append(f"  skipped '{entry}': no saved files inside it")
            continue
        display_name = suffix.replace("-", " ")
        # The launcher finds saves via sanitize_name(name); make sure this name maps back
        # to this exact folder, otherwise the ghost wouldn't see its own saves.
        if helpers.sanitize_name(display_name) != suffix:
            notes.append(f"  skipped '{entry}': couldn't derive a name that matches the folder")
            continue
        orphans.append((game_id, display_name, folder, backup_dir))

    # ---- one ghost per game name: keep the folder with the newest saves ----
    by_key = {}
    for o in orphans:
        # Same form as known_keys above (sanitized, lowercase), so names compare like-for-like.
        by_key.setdefault(helpers.sanitize_name(o[1]).lower(), []).append(o)

    to_add = []
    for key, group in by_key.items():
        if key in known_keys:
            for o in group:
                notes.append(f"  skipped '{os.path.basename(o[2])}': a game with this name is already in your library")
            continue
        group.sort(key=lambda o: newest_mtime(o[3]), reverse=True)
        keep = group[0]
        to_add.append(keep)
        for o in group[1:]:
            notes.append(
                f"  '{os.path.basename(o[2])}' is an older copy of '{keep[1]}' - kept '{os.path.basename(keep[2])}' "
                f"(newer saves); the older folder was left untouched on disk"
            )

    if not to_add:
        print("\nNo orphaned save folders found - every save folder already belongs to a game in your library.")
        for n in notes:
            print(n)
        return

    to_add.sort(key=lambda o: o[0])
    print(f"\nFound {len(to_add)} game(s) to add as ghosts:")
    for game_id, name, folder, backup_dir in to_add:
        when = datetime.datetime.fromtimestamp(newest_mtime(backup_dir)).strftime("%Y-%m-%d %H:%M")
        print(f"  [{game_id}] {name}   ({file_count(backup_dir)} save file(s), last saved {when})")
    if notes:
        print("\nAlso noted:")
        for n in notes:
            print(n)
    print("\nPlaytime for these is unknown, so they'll start at 0 minutes.")

    answer = input("\nAdd these as ghosts? Type y and press Enter to continue (anything else cancels): ").strip().lower()
    if answer != "y":
        print("Cancelled - nothing was changed.")
        return

    # ---- back up the database, then insert ----
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = f"{db.DB_PATH}.before-ghosts-{stamp}.bak"
    shutil.copy2(db.DB_PATH, bak)
    print(f"\nDatabase backed up to: {bak}")

    conn = sqlite3.connect(db.DB_PATH)
    try:
        cur = conn.cursor()
        for game_id, name, folder, backup_dir in to_add:
            cur.execute(
                "INSERT INTO games (id, name, exe_path, save_path, last_played, total_minutes, archived) "
                "VALUES (?, ?, '', '', NULL, 0, 1)",
                (game_id, name)
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"Something went wrong, nothing was added: {e}")
        return
    finally:
        conn.close()
    print(f"Added {len(to_add)} ghost(s).")

    # ---- cover/hero art (needs internet + your SteamGridDB key; failures are harmless) ----
    print("\nFetching cover art (this can take a few seconds per game)...")
    for game_id, name, _, _ in to_add:
        try:
            ok = helpers.fetch_game_art(game_id, name)
            print(f"  {name}: {'art downloaded' if ok else 'no art found (it will show a plain card)'}")
        except Exception as e:
            print(f"  {name}: art fetch failed ({e}) - it will show a plain card")

    print("\nDone. Start Respawn Point - the new ghosts are at the end of the Games Library.")


if __name__ == "__main__":
    main()
