"""Single-process document storage with optional SQLite migration."""
import json
import os
from pathlib import Path
import sqlite3
import tempfile


class Documents:
    def __init__(self, directory, seeds, sqlite=False):
        self.root = Path(directory)
        self.seeds = Path(seeds)
        self.db = None
        if sqlite:
            self.db = sqlite3.connect(self.root / "study.sqlite3")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("CREATE TABLE IF NOT EXISTS documents(name TEXT PRIMARY KEY, body TEXT NOT NULL)")

    def load(self, name, default):
        if self.db:
            row = self.db.execute("SELECT body FROM documents WHERE name=?", (name,)).fetchone()
            if row:
                return json.loads(row[0])
        for path in (self.root / name, self.seeds / name):
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                if self.db:
                    self.save(name, data)
                return data
        return default

    def save(self, name, data):
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if self.db:
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO documents VALUES (?, ?)", (name, body))
            return
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False, mode="w", encoding="utf-8") as f:
            try:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            except BaseException:
                f.close()
                Path(f.name).unlink(missing_ok=True)
                raise
        try:
            os.replace(f.name, self.root / name)
        finally:
            Path(f.name).unlink(missing_ok=True)


def export_documents(source, target):
    """Export into a new directory only, leaving source and old JSON intact."""
    from contextlib import closing

    database = Path(source, "study.sqlite3")
    if not database.is_file():
        raise FileNotFoundError(database)
    with closing(sqlite3.connect(database)) as db:
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("SQLite check failed")
        rows = db.execute("SELECT name, body FROM documents").fetchall()
        if not rows:
            raise ValueError("Empty database")
        directory = Path(target)
        directory.mkdir(mode=0o700)
        dest = Documents(directory, directory)
        for name, body in rows:
            if Path(name).name != name or not name.endswith(".json"):
                raise ValueError("Invalid document name")
            dest.save(name, json.loads(body))


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Export SQLite documents to a new JSON directory")
    parser.add_argument("source")
    parser.add_argument("target")
    args = parser.parse_args()
    export_documents(args.source, args.target)
