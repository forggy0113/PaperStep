"""Per-paper accounting is independent of the disposable, versioned reading results."""
from contextlib import closing
from hashlib import sha256
import json
import secrets
import sqlite3


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode()).hexdigest()


class Cache:
    def __init__(self, folder, content, variant):
        self.path = folder / (sha256(content).hexdigest() + '.sqlite3')
        self.variant = digest(variant)
        self.owner = secrets.token_hex(16)
        self.results = {}
        self.used, self.records = 0, {}
        folder.mkdir(parents=True, exist_ok=True)
        existing = self.path.exists()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS account (id INTEGER PRIMARY KEY, owner TEXT, data TEXT, checksum TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS variants (variant TEXT PRIMARY KEY, data TEXT, checksum TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS results (variant TEXT, work TEXT, data TEXT, checksum TEXT, '
                       'PRIMARY KEY (variant, work))')
            row = db.execute('SELECT data, checksum FROM account WHERE id = 1').fetchone()
            if row:
                if digest([self.path.stem, row[0]]) != row[1]:
                    raise ValueError
                account = json.loads(row[0])
                if isinstance(account, list) and len(account) == 2:
                    self.used, legacy = account
                    if type(self.used) is not int or self.used < 0 or not isinstance(legacy, dict):
                        raise ValueError
                elif type(account) is int and account >= 0:
                    self.used = account
                else:
                    raise ValueError
            elif (existing or db.execute('SELECT 1 FROM variants LIMIT 1').fetchone()
                  or db.execute('SELECT 1 FROM results LIMIT 1').fetchone()):
                raise ValueError
            vrow = db.execute('SELECT data, checksum FROM variants WHERE variant = ?', (self.variant,)).fetchone()
            if vrow:
                if digest([self.path.stem, self.variant, vrow[0]]) != vrow[1]:
                    raise ValueError
                self.records = json.loads(vrow[0])
                if not isinstance(self.records, dict):
                    raise ValueError
            for work, data, checksum in db.execute('SELECT work, data, checksum FROM results WHERE variant=?', (self.variant,)):
                if digest([self.path.stem, self.variant, work, data]) == checksum:
                    self.results[work] = json.loads(data)
            self._account(db)

    def _account(self, db):
        data = json.dumps(self.used, ensure_ascii=False)
        db.execute('INSERT OR REPLACE INTO account VALUES (1, ?, ?, ?)',
                   (self.owner, data, digest([self.path.stem, data])))

    def _variants(self, db):
        data = json.dumps(self.records, ensure_ascii=False)
        db.execute('INSERT OR REPLACE INTO variants VALUES (?, ?, ?)',
                   (self.variant, data, digest([self.path.stem, self.variant, data])))

    def save(self, work=None, result=None, *, purge=False):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT owner FROM account WHERE id=1').fetchone() != (self.owner,):
                raise ValueError
            self._account(db)
            self._variants(db)
            if purge:
                db.execute('PRAGMA secure_delete=ON')
                db.execute('DELETE FROM results')
            elif work is not None:
                data = json.dumps(result, ensure_ascii=False)
                db.execute('INSERT OR REPLACE INTO results VALUES (?, ?, ?, ?)',
                           (self.variant, work, data, digest([self.path.stem, self.variant, work, data])))
        if purge:
            self.results.clear()
        elif work is not None:
            self.results[work] = result
