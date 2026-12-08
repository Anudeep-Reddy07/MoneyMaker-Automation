import os
import sqlite3
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/next_publish_slot.py'


def invoke(db, now, *args):
    env = {**os.environ, 'ANIMAL_DB_PATH': str(db), 'PUBLISH_MIN_LEAD_MINUTES': '20',
           'PUBLISH_SLOTS_IST': '10:30,13:00,15:30,18:00'}
    return subprocess.run([sys.executable, str(SCRIPT), '--now', now, *args],
                          env=env, capture_output=True, text=True)


def database(tmp_path):
    db = tmp_path / 'animal.db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)')
    return db


def test_sequence_and_pruning(tmp_path):
    db = database(tmp_path)
    now = '2026-12-08T04:00:00Z'
    expected = ['2026-12-08T05:00:00Z', '2026-12-08T07:30:00Z',
                '2026-12-08T10:00:00Z', '2026-12-08T12:30:00Z', '2026-12-09T05:00:00Z']
    for slot in expected:
        assert invoke(db, now).stdout.strip() == slot
        for _ in range(2):
            result = invoke(db, now, '--reserve', slot)
            assert result.returncode == 0 and result.stdout == ''
    invoke(db, '2026-12-09T04:00:00Z')
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT value FROM meta').fetchone()[0] == expected[-1]


def test_random_start_times(tmp_path):
    db = database(tmp_path)
    slots = []
    for now in ['2026-12-07T22:57:00+05:30', '2026-12-07T18:35:00+05:30', '2026-12-08T05:29:00+05:30']:
        slot = invoke(db, now).stdout.strip()
        assert invoke(db, now, '--reserve', slot).returncode == 0
        slots.append(slot)
    assert len(set(slots)) == 3


def test_backlog_and_errors(tmp_path):
    db = database(tmp_path)
    now = '2026-12-08T04:00:00Z'
    assert invoke(db, now, '--check-backlog', '30').returncode == 0
    for _ in range(7):
        slot = invoke(db, now).stdout.strip()
        invoke(db, now, '--reserve', slot)
    result = invoke(db, now, '--check-backlog', '30')
    assert result.returncode == 3 and 'backlog full: next free slot' in result.stderr
    assert invoke(db, now, '--reserve', '2026-12-08T05:01:00Z').returncode == 1
    result = invoke(tmp_path / 'missing.db', now)
    assert result.returncode == 0 and result.stdout == '2026-12-08T05:00:00Z\n'
    assert 'slot state unavailable' in result.stderr


def test_meta_only_export(tmp_path):
    from scripts.animal_topics.db import restore, export
    root = SCRIPT.parents[1]
    db, dump = tmp_path / 'animal.db', tmp_path / 'animal.sql'
    dump.write_text((root / 'scripts/animal_topics.sql').read_text())
    restore(str(db), str(dump))
    assert invoke(db, '2026-12-08T04:00:00Z', '--reserve', '2026-12-08T05:00:00Z').returncode == 0
    export(str(db), str(dump))
    restore(str(db), str(dump))
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='publish_slots_taken'").fetchone()[0] == '2026-12-08T05:00:00Z'
