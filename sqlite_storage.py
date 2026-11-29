"""Transactional local snapshots. CSVs are migration inputs or explicit exports only."""
import csv
import datetime as dt
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time

COLUMNS = ('kingdom','x','y','map_id','name','player_id','status','status_source',
           'last_status_utc','last_seen_utc','observations')
PATTERN = re.compile(r'^(\d+)_(\d{8}_\d{6}_\d{6})(?:_migrated_\d+)?\.csv$')

def connect(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(folder / 'scanner_results.db'), timeout=30)
    db.row_factory = sqlite3.Row
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA synchronous=FULL')
        db.executescript('''
          CREATE TABLE IF NOT EXISTS scans (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
            kingdom TEXT NOT NULL, stamp TEXT NOT NULL, created REAL NOT NULL,
            revision INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS castles (
            scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
            ordinal INTEGER NOT NULL,
            kingdom TEXT NOT NULL, x TEXT NOT NULL, y TEXT NOT NULL, map_id TEXT NOT NULL,
            name TEXT NOT NULL, player_id TEXT NOT NULL, status TEXT NOT NULL,
            status_source TEXT NOT NULL, last_status_utc TEXT NOT NULL,
            last_seen_utc TEXT NOT NULL, observations TEXT NOT NULL,
            PRIMARY KEY(scan_id, ordinal));
          CREATE INDEX IF NOT EXISTS castle_identity ON castles
            (scan_id, kingdom, x, y, name, player_id, last_seen_utc);
          CREATE INDEX IF NOT EXISTS castle_player ON castles(scan_id, player_id);
          CREATE INDEX IF NOT EXISTS scan_history ON scans(kingdom, stamp, id);
          CREATE TABLE IF NOT EXISTS csv_imports (
            source TEXT PRIMARY KEY, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
            mtime INTEGER NOT NULL, scan_id INTEGER REFERENCES scans(id) ON DELETE SET NULL);
        ''')
        return db
    except Exception:
        db.close()
        raise

def text_value(value):
    if isinstance(value, dt.datetime):
        return value.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
    return '' if value is None else str(value)

def _insert(db, name, rows, kingdom, stamp, created):
    cur = db.execute('INSERT INTO scans(name,kingdom,stamp,created) VALUES(?,?,?,?)',
                     (name, str(kingdom), str(stamp), created))
    scan_id = cur.lastrowid
    db.executemany('INSERT INTO castles VALUES(' + ','.join('?' for _ in range(13)) + ')',
                   ((scan_id, i, *(row.get(c, '') for c in COLUMNS)) for i, row in enumerate(rows)))
    return scan_id

def save_scan(rows, kingdom, stamp, folder):
    name = f'{kingdom}_{stamp.strftime("%Y%m%d_%H%M%S_%f")}.csv'
    normalized = [dict(zip(COLUMNS, (text_value(v) for v in row))) for row in rows]
    db = connect(folder)
    try:
        with db:
            _insert(db, name, normalized, kingdom, text_value(stamp), time.time())
    finally:
        db.close()
    # A logical snapshot reference, not an eagerly generated CSV.
    return str(Path(folder).resolve() / name)

def migrate_csvs(folder, source_folder=None):
    """Import each unchanged legacy file once. Never modify or delete source CSVs."""
    folder = Path(folder)
    errors = []
    source_folder = Path(source_folder) if source_folder is not None else folder
    db = connect(folder)
    try:
        for path in source_folder.glob('*.csv'):
            match = PATTERN.fullmatch(path.name)
            if not match:
                continue
            try:
                stat = path.stat()
                source = str(path.resolve())
                previous = db.execute('SELECT * FROM csv_imports WHERE source=?', (source,)).fetchone()
                if previous and previous['size']==stat.st_size and previous['mtime']==stat.st_mtime_ns:
                    continue
                data = path.read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                if previous:
                    # A legacy CSV changed after migration: never overwrite database history/power.
                    if digest != previous['sha256']:
                        errors.append(f'{path.name}: changed since import; database snapshot preserved')
                    continue
                with path.open(encoding='utf-8-sig', newline='') as f:
                    reader = csv.DictReader(f)
                    if not set(COLUMNS).issubset(reader.fieldnames or []):
                        raise ValueError('missing scanner columns')
                    rows = [{c: row.get(c) or '' for c in COLUMNS} for row in reader]
                stamps = {r['last_seen_utc'] for r in rows}
                if len(stamps)>1 or any(r['kingdom']!=match[1] for r in rows):
                    raise ValueError('inconsistent kingdom or scan timestamp')
                stamp = next(iter(stamps), dt.datetime.strptime(match[2], '%Y%m%d_%H%M%S_%f').isoformat(' '))
                with db:
                    existing = db.execute('SELECT id FROM scans WHERE name=?', (path.name,)).fetchone()
                    scan_id = existing['id'] if existing else _insert(db,path.name,rows,match[1],stamp,stat.st_ctime)
                    db.execute('INSERT INTO csv_imports VALUES(?,?,?,?,?)',
                               (source,digest,stat.st_size,stat.st_mtime_ns,scan_id))
            except (OSError, UnicodeError, csv.Error, ValueError, sqlite3.Error) as exc:
                errors.append(f'{path.name}: {exc}')
    finally:
        db.close()
    return errors

def snapshot_exists(path):
    path = Path(path)
    if not (path.parent/'scanner_results.db').is_file():
        return False
    db = connect(path.parent)
    try:
        return db.execute('SELECT 1 FROM scans WHERE name=?',(path.name,)).fetchone() is not None
    finally:
        db.close()

def read_rows(path):
    path = Path(path)
    db = connect(path.parent)
    try:
        scan = db.execute('SELECT id FROM scans WHERE name=?',(path.name,)).fetchone()
        if not scan:
            raise FileNotFoundError('SQLite snapshot missing: '+path.name)
        return [{c: r[c] for c in COLUMNS} for r in db.execute(
            'SELECT c.* FROM castles c WHERE scan_id=? ORDER BY ordinal',(scan['id'],))]
    finally:
        db.close()

class SnapshotCache:
    """Worker-owned cache: only new or changed scans are fetched again."""
    def __init__(self):
        self.cache = {}

    def load(self, folder, active=None):
        folder = Path(folder).resolve()
        db = connect(folder)
        try:
            meta = list(db.execute('SELECT * FROM scans ORDER BY stamp DESC, id DESC'))
            current = {}
            scans = []
            for scan in meta:
                path = folder/scan['name']
                key = (str(path),scan['revision'])
                rows = self.cache.get(key)
                if rows is None:
                    rows = [{c:r[c] for c in COLUMNS} for r in db.execute(
                        'SELECT * FROM castles WHERE scan_id=? ORDER BY ordinal',(scan['id'],))]
                current[key] = rows
                scans.append((path, rows))
            if active is not None and snapshot_exists(active):
                active = Path(active).resolve()
                matching = next((s for s in scans if s[0]==active),None)
                if matching:
                    scans.remove(matching)
                    scans.insert(0,matching)
                elif active.parent != folder:
                    scans.insert(0,(active,read_rows(active)))
            self.cache = current
            return scans
        finally:
            db.close()

def update_power(target, value):
    path = Path(target['csv'])
    db = connect(path.parent)
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            scan = db.execute('SELECT id FROM scans WHERE name=?',(path.name,)).fetchone()
            if not scan:
                raise ValueError('Snapshot missing')
            args = [scan['id'], *(str(target[k] or '') for k in ('kingdom','x','y','name','player_id','stamp'))]
            where = 'scan_id=? AND kingdom=? AND x=? AND y=? AND name=? AND player_id=? AND last_seen_utc=?'
            count = db.execute('SELECT COUNT(*) FROM castles WHERE '+where,args).fetchone()[0]
            if count!=1:
                raise ValueError(f'Expected one matching snapshot record, found {count}')
            db.execute('UPDATE castles SET status_source=? WHERE '+where,[f'{value:.3f}',*args])
            db.execute('UPDATE scans SET revision=revision+1 WHERE id=?',(scan['id'],))
    finally:
        db.close()

def matching_record(target):
    """Resolve exactly one snapshot identity using the compound index."""
    path = Path(target['csv'])
    db = connect(path.parent)
    try:
        rows = list(db.execute('''SELECT c.* FROM castles c JOIN scans s ON s.id=c.scan_id
            WHERE s.name=? AND c.kingdom=? AND c.x=? AND c.y=? AND c.name=?
              AND c.player_id=? AND c.last_seen_utc=?''',
            (path.name, *(str(target[k] or '') for k in ('kingdom','x','y','name','player_id','stamp')))))
        if len(rows)!=1:
            raise ValueError(f'Expected one matching snapshot record, found {len(rows)}')
        return {c: rows[0][c] for c in COLUMNS}
    finally:
        db.close()

def export_snapshot(path, destination=None):
    """Export an immutable upload copy, or an explicit user-selected CSV destination."""
    path = Path(path)
    rows = read_rows(path)
    if destination is None:
        folder = Path(tempfile.mkdtemp(prefix='gotwic-upload-'))
        destination = folder/path.name
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=destination.parent, suffix='.tmp')
    try:
        with os.fdopen(fd,'w',encoding='utf-8-sig',newline='') as out:
            writer = csv.DictWriter(out,fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary,destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return destination

def cleanup(folder, days=0, all_scans=False):
    """Retention removes DB snapshots, not migration source files or arbitrary user CSVs."""
    db = connect(folder)
    try:
        with db:
            if all_scans:
                return db.execute('DELETE FROM scans').rowcount
            if days>0:
                return db.execute('DELETE FROM scans WHERE created<?',(time.time()-days*86400,)).rowcount
            return 0
    finally:
        db.close()
