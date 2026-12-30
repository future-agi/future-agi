import os, stat
from futureagi_migrate.journal import LockHeld, MigrationLock, StateJournal

def test_lock_and_journal(tmp_path):
    lock=MigrationLock(tmp_path/'migration.lock'); lock.acquire(phase='test')
    assert stat.S_IMODE((tmp_path/'migration.lock').stat().st_mode)==0o600
    other=MigrationLock(tmp_path/'migration.lock')
    try:
        other.acquire()
        assert False
    except LockHeld: pass
    lock.release(); assert not (tmp_path/'migration.lock').exists()
    j=StateJournal(tmp_path/'migration_state.sqlite'); j.set_watermark('x',{'n':1}); assert j.get_watermark('x')['n']==1; j.event('x','done'); j.receipt('x',{'ok':True}); j.close()
