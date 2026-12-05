"""
============================================================
 Chess server — online play + two SQLite databases.
============================================================

WHAT THIS IS
  A small web server built only from Python's standard library (no pip
  installs). It does three jobs:

    1. Serves the game files (chessHTML.html, jschess.js).

    2. Relays moves between the two players (it doesn't understand chess —
       each browser runs the engine; the server just shuttles moves).

    3. Stores data in TWO database tables inside one SQLite file (chess.db):
         • users  — every account's username + password (both must be UNIQUE).
         • games  — the history of finished games (who played, who won, when).

  SQLite is a real database that lives in a single file and is built into
  Python (module `sqlite3`) — nothing to install.

HOW TO RUN
      python server.py
  Then open the URL it prints.

THE API (messages the browser sends us)
  Accounts:
    POST /register {name, password} -> {ok:true, name} OR {ok:false, error}
        Rejects a username already taken, OR a password already used by
        someone else (both must be unique — that's the assignment rule).
    POST /login    {name, password} -> {ok:true, name} OR {ok:false, error}
  Online game relay:
    POST /join   {playerId, name}            -> {color, gameId, white, black}
    GET  /moves                              -> {gameId, moves, white, black}
    POST /move   {playerId, from, to, promotion} -> {ok} or error
    POST /reset  {playerId}                  -> {ok, gameId}
  Game history:
    POST /gameover {white, black, result, moves} -> {ok}
    GET  /history                            -> {games:[...]}  (most recent first)
============================================================
"""

import os
import json
import socket
import sqlite3
import hashlib
import functools
import threading
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

# Always work relative to THIS script's folder, so launching from anywhere
# (or double-clicking) still finds the files and the database.
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_env_file():
    """Load KEY=value lines from a local .env / .env.local into the environment,
    so DATABASE_URL works in local development. On a host like Render the real
    environment variables are already set and these files won't exist."""
    for fname in ('.env', '.env.local'):
        path = os.path.join(SCRIPT_DIR, fname)
        if not os.path.exists(path):
            continue
        with open(path, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, value = line.split('=', 1)
                os.environ.setdefault(key.strip(), value.strip())


_load_env_file()

# --- Which database back-end? ------------------------------------------------
# If DATABASE_URL is set (a Neon Postgres URL — locally via .env, or set on the
# host), we use Postgres, which PERSISTS across restarts and redeploys. If it's
# not set, we fall back to a local SQLite file (handy for offline development).
DATABASE_URL = os.environ.get('DATABASE_URL')
USE_PG = bool(DATABASE_URL)
if USE_PG:
    import psycopg  # the Postgres driver, only imported when we actually use it

# Where the SQLite file lives (used ONLY when DATABASE_URL is not set). A host
# can still point it at a persistent disk via the CHESS_DB env var.
DB_PATH = os.environ.get('CHESS_DB', os.path.join(SCRIPT_DIR, 'chess.db'))

# The port to listen on. Cloud hosts (like Render) tell us which port to use
# through the PORT environment variable; locally we fall back to 8000.
PORT = int(os.environ.get('PORT', '8000'))

# The built-in Host / admin account (it can see every user). The defaults make
# it work out of the box, but you can override them with environment variables —
# RECOMMENDED on a public repo so the real password isn't visible in the code:
# set ADMIN_NAME and ADMIN_PASSWORD in your host's (Render's) settings.
ADMIN_NAME = os.environ.get('ADMIN_NAME', 'Jacob')
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', 'yaakov2009')

# ---------------------------------------------------------------
#  DATABASES (SQLite) — two tables in one file: users + games
# ---------------------------------------------------------------
# Every request runs on its own thread, and SQLite connections aren't meant
# to be shared across threads, so we open a FRESH connection per operation
# (cheap for a file DB) and guard writes with this lock to avoid clashes.
db_lock = threading.Lock()


def db_connect():
    """Open a fresh connection to whichever back-end is active."""
    if USE_PG:
        return psycopg.connect(DATABASE_URL)
    return sqlite3.connect(DB_PATH)


def q(sql):
    """SQLite uses `?` placeholders, Postgres uses `%s`. We write every query
    with `?` and translate here, so the rest of the code is identical for both."""
    return sql.replace('?', '%s') if USE_PG else sql


# A "duplicate value" error is a different class in each driver — catch whichever
# applies so the admin-seed and registration code works on both back-ends.
if USE_PG:
    DB_INTEGRITY = (psycopg.errors.IntegrityError, sqlite3.IntegrityError)
else:
    DB_INTEGRITY = (sqlite3.IntegrityError,)


def init_db():
    """Create the two tables the first time the server runs (safe to call every
    start — IF NOT EXISTS), then make sure the admin exists. The only difference
    between back-ends is the auto-increment id column, so we branch on that."""
    # SERIAL (Postgres) vs INTEGER AUTOINCREMENT (SQLite) for the primary key.
    id_col = 'id SERIAL PRIMARY KEY' if USE_PG else 'id INTEGER PRIMARY KEY AUTOINCREMENT'
    with db_lock, db_connect() as conn:
        # TABLE 1 — users. UNIQUE on name and password_hash forbids duplicates;
        # is_admin is 1 for the Host account, 0 for every normal user.
        conn.execute('''
            CREATE TABLE IF NOT EXISTS users (
                ''' + id_col + ''',
                name          TEXT UNIQUE NOT NULL,
                password_hash TEXT UNIQUE NOT NULL,
                created_at    TEXT NOT NULL,
                is_admin      INTEGER NOT NULL DEFAULT 0
            )
        ''')
        # Migration for databases created BEFORE the admin feature: add is_admin
        # if it's missing. Postgres has ADD COLUMN IF NOT EXISTS; SQLite doesn't,
        # so for SQLite we check the column list first.
        if USE_PG:
            conn.execute('ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin INTEGER NOT NULL DEFAULT 0')
        else:
            cols = [r[1] for r in conn.execute('PRAGMA table_info(users)').fetchall()]
            if 'is_admin' not in cols:
                conn.execute('ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0')
        # TABLE 2 — games. One row per finished game.
        conn.execute('''
            CREATE TABLE IF NOT EXISTS games (
                ''' + id_col + ''',
                white      TEXT,
                black      TEXT,
                result     TEXT,
                moves      INTEGER,
                played_at  TEXT NOT NULL
            )
        ''')
        conn.commit()
    ensure_admin()


def ensure_admin():
    """Make sure the Host/admin account exists and is flagged as an admin.
    Runs on every startup; creates the account the first time."""
    pwh = hash_password(ADMIN_PASSWORD)
    now = datetime.now().strftime('%Y-%m-%d %H:%M')
    with db_lock, db_connect() as conn:
        try:
            row = conn.execute(q('SELECT id FROM users WHERE name = ?'), (ADMIN_NAME,)).fetchone()
            if row:
                # Already there — just make sure it is marked as an admin.
                conn.execute(q('UPDATE users SET is_admin = 1 WHERE name = ?'), (ADMIN_NAME,))
            else:
                conn.execute(
                    q('INSERT INTO users (name, password_hash, created_at, is_admin) VALUES (?, ?, ?, 1)'),
                    (ADMIN_NAME, pwh, now)
                )
            conn.commit()
        except DB_INTEGRITY:
            # Rare: the admin password is already used by another account, so the
            # UNIQUE(password_hash) rule blocks the insert. Roll back and skip.
            try:
                conn.rollback()
            except Exception:
                pass


def hash_password(pw):
    """Turn a password into a fixed-length fingerprint so we never store the
    real password text. Same password -> same hash, which is what lets us
    check 'is this password already used?'.
    NOTE: real apps add a random 'salt' per user (so identical passwords get
    different hashes) and DON'T force passwords to be unique — but salting
    would break the 'unique password' rule this assignment asks for, so we
    use a plain SHA-256 here on purpose."""
    return hashlib.sha256(pw.encode('utf-8')).hexdigest()


# ---------------------------------------------------------------
#  IN-MEMORY GAME STATE (the live online game; resets when server restarts)
# ---------------------------------------------------------------
state_lock = threading.Lock()
moves = []            # ordered list of {from, to, promotion} for the current game
players = {}          # playerId -> color ('w' / 'b' / 'spectator')
names = {'w': None, 'b': None}  # the display names of the current White / Black players
game_id = 1           # bumped on every /reset so browsers notice a new game


def assign_color(player_id, name):
    """Give this player a color (White to the first, Black to the second,
    spectator after that), remembering their name for the game-history record."""
    if player_id in players:
        color = players[player_id]
    else:
        taken = [c for c in players.values() if c in ('w', 'b')]
        if 'w' not in taken:
            color = 'w'
        elif 'b' not in taken:
            color = 'b'
        else:
            color = 'spectator'
        players[player_id] = color
    # Record the name against the color (so /gameover can store who played).
    if color in ('w', 'b') and name:
        names[color] = name
    return color


class Handler(SimpleHTTPRequestHandler):
    """Serves files AND handles our JSON API paths."""

    # ---- small helpers -------------------------------------------
    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get('Content-Length', 0))
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode('utf-8'))
        except json.JSONDecodeError:
            return {}

    # ---- GET: API reads, or serve a file -------------------------
    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/moves':
            with state_lock:
                self.send_json({'gameId': game_id, 'moves': moves,
                                'white': names['w'], 'black': names['b']})
            return
        if path == '/history':
            self.handle_history()
            return
        if self.path == '/':
            self.path = '/chessHTML.html'
        return SimpleHTTPRequestHandler.do_GET(self)

    # ---- POST: all our "write" endpoints -------------------------
    def do_POST(self):
        route = {
            '/register':          self.handle_register,
            '/login':             self.handle_login,
            '/admin/users':       self.handle_admin_users,
            '/admin/delete-user': self.handle_admin_delete_user,
            '/join':              self.handle_join,
            '/move':              self.handle_move,
            '/reset':             self.handle_reset,
            '/gameover':          self.handle_gameover,
        }.get(self.path)
        if route:
            route()
        else:
            self.send_json({'error': 'unknown endpoint'}, status=404)

    # ---- accounts (the USERS database) ---------------------------
    def handle_register(self):
        data = self.read_json()
        name = (data.get('name') or '').strip()
        password = data.get('password') or ''
        # Basic validation.
        if not name or not password:
            self.send_json({'ok': False, 'error': 'Enter both a username and a password.'})
            return
        if len(name) > 20:
            self.send_json({'ok': False, 'error': 'Username must be 20 characters or fewer.'})
            return
        pwh = hash_password(password)
        with db_lock, db_connect() as conn:
            # Rule 1: username must be unused.
            if conn.execute(q('SELECT 1 FROM users WHERE name = ?'), (name,)).fetchone():
                self.send_json({'ok': False, 'error': 'That username is already taken.'})
                return
            # Rule 2: password must be unused (the assignment's "no repetition").
            if conn.execute(q('SELECT 1 FROM users WHERE password_hash = ?'), (pwh,)).fetchone():
                self.send_json({'ok': False, 'error': 'That password is already in use — please pick another.'})
                return
            conn.execute(
                q('INSERT INTO users (name, password_hash, created_at) VALUES (?, ?, ?)'),
                (name, pwh, datetime.now().strftime('%Y-%m-%d %H:%M'))
            )
            conn.commit()
        self.send_json({'ok': True, 'name': name})

    def handle_login(self):
        data = self.read_json()
        name = (data.get('name') or '').strip()
        password = data.get('password') or ''
        pwh = hash_password(password)
        with db_lock, db_connect() as conn:
            row = conn.execute(
                q('SELECT name, is_admin FROM users WHERE name = ? AND password_hash = ?'),
                (name, pwh)
            ).fetchone()
        if row:
            # isAdmin tells the browser whether to show the admin panel.
            self.send_json({'ok': True, 'name': row[0], 'isAdmin': bool(row[1])})
        else:
            self.send_json({'ok': False, 'error': 'Wrong username or password.'})

    # ---- admin: the Host account can list every user -------------
    def handle_admin_users(self):
        """Return the list of all users, but ONLY to a verified admin. The
        caller must send the admin's own name + password to prove who they are."""
        data = self.read_json()
        name = (data.get('name') or '').strip()
        password = data.get('password') or ''
        pwh = hash_password(password)
        with db_lock, db_connect() as conn:
            # Verify the requester really is an admin before handing over anything.
            me = conn.execute(
                q('SELECT is_admin FROM users WHERE name = ? AND password_hash = ?'),
                (name, pwh)
            ).fetchone()
            if not me or not me[0]:
                self.send_json({'ok': False, 'error': 'Admins only.'}, status=403)
                return
            rows = conn.execute(
                'SELECT name, created_at, is_admin FROM users ORDER BY is_admin DESC, id ASC'
            ).fetchall()
            users = []
            for r in rows:
                uname = r[0]
                games = conn.execute(
                    q('SELECT COUNT(*) FROM games WHERE white = ? OR black = ?'), (uname, uname)
                ).fetchone()[0]
                # Note: we send the username and stats, NOT the password — we only
                # store a one-way hash of it, so the real password can't be shown.
                users.append({'name': uname, 'createdAt': r[1],
                              'isAdmin': bool(r[2]), 'games': games})
        self.send_json({'ok': True, 'users': users})

    def handle_admin_delete_user(self):
        """Delete one normal user — admins only. Admin accounts can't be deleted
        (so the Host can't lock themselves out). Past games stay in the history."""
        data = self.read_json()
        name = (data.get('name') or '').strip()       # the admin's own name
        password = data.get('password') or ''
        target = (data.get('target') or '').strip()   # the user to remove
        pwh = hash_password(password)
        with db_lock, db_connect() as conn:
            me = conn.execute(
                q('SELECT is_admin FROM users WHERE name = ? AND password_hash = ?'),
                (name, pwh)
            ).fetchone()
            if not me or not me[0]:
                self.send_json({'ok': False, 'error': 'Admins only.'}, status=403)
                return
            trow = conn.execute(q('SELECT is_admin FROM users WHERE name = ?'), (target,)).fetchone()
            if not trow:
                self.send_json({'ok': False, 'error': 'No such user.'})
                return
            if trow[0]:
                self.send_json({'ok': False, 'error': "Can't delete an admin account."})
                return
            conn.execute(q('DELETE FROM users WHERE name = ?'), (target,))
            conn.commit()
        self.send_json({'ok': True})

    # ---- online game relay ---------------------------------------
    def handle_join(self):
        data = self.read_json()
        player_id = data.get('playerId')
        name = (data.get('name') or '').strip()
        if not player_id:
            self.send_json({'error': 'missing playerId'}, status=400)
            return
        with state_lock:
            color = assign_color(player_id, name)
            self.send_json({'color': color, 'gameId': game_id,
                            'white': names['w'], 'black': names['b']})

    def handle_move(self):
        data = self.read_json()
        player_id = data.get('playerId')
        with state_lock:
            color = players.get(player_id)
            if color not in ('w', 'b'):
                self.send_json({'error': 'not a player'}, status=403)
                return
            expected = 'w' if len(moves) % 2 == 0 else 'b'
            if color != expected:
                self.send_json({'error': 'not your turn'}, status=409)
                return
            moves.append({
                'from': data.get('from'),
                'to': data.get('to'),
                'promotion': data.get('promotion', ''),
            })
            self.send_json({'ok': True, 'count': len(moves)})

    def handle_reset(self):
        global moves, game_id
        data = self.read_json()
        player_id = data.get('playerId')
        with state_lock:
            if players.get(player_id) not in ('w', 'b'):
                self.send_json({'error': 'not a player'}, status=403)
                return
            moves = []
            game_id += 1
            self.send_json({'ok': True, 'gameId': game_id})

    # ---- game history (the GAMES database) -----------------------
    def handle_gameover(self):
        data = self.read_json()
        white = (data.get('white') or 'White')
        black = (data.get('black') or 'Black')
        result = data.get('result')
        nmoves = data.get('moves', 0)
        if result not in ('white', 'black', 'draw'):
            self.send_json({'ok': False, 'error': 'bad result'}, status=400)
            return
        with db_lock, db_connect() as conn:
            conn.execute(
                q('INSERT INTO games (white, black, result, moves, played_at) VALUES (?, ?, ?, ?, ?)'),
                (white, black, result, nmoves, datetime.now().strftime('%Y-%m-%d %H:%M'))
            )
            conn.commit()
        self.send_json({'ok': True})

    def handle_history(self):
        with db_lock, db_connect() as conn:
            rows = conn.execute(
                'SELECT white, black, result, moves, played_at FROM games ORDER BY id DESC LIMIT 20'
            ).fetchall()
        games = [{'white': r[0], 'black': r[1], 'result': r[2], 'moves': r[3], 'playedAt': r[4]}
                 for r in rows]
        self.send_json({'games': games})

    def log_message(self, fmt, *args):
        pass  # keep the console quiet


def get_lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return '127.0.0.1'


if __name__ == '__main__':
    init_db()  # make sure the two tables exist before we accept any requests
    handler = functools.partial(Handler, directory=SCRIPT_DIR)
    server = ThreadingHTTPServer(('', PORT), handler)
    lan_ip = get_lan_ip()
    print('=' * 52)
    print('  Chess server running!')
    print('  This computer:   http://localhost:%d/' % PORT)
    print('  Other players:   http://%s:%d/' % (lan_ip, PORT))
    print('  Database file:   %s' % DB_PATH)
    print('  Press Ctrl+C to stop.')
    print('=' * 52)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nServer stopped.')
        server.shutdown()
