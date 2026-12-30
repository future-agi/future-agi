import json, subprocess, sys
from pathlib import Path
PKG=Path(__file__).parents[2]
def run(tmp,*args): return subprocess.run([sys.executable,'-m','futureagi_migrate','--state-dir',str(tmp),*args],env={**__import__('os').environ,'PYTHONPATH':str(PKG)},capture_output=True,text=True)
def test_plan_and_dry_run(tmp_path):
    p=run(tmp_path,'plan'); assert p.returncode==0; assert json.loads(p.stdout)['object_count']>=107
    assert run(tmp_path,'--dry-run','rollback').returncode==0
    assert run(tmp_path,'rollback').returncode==3
    assert run(tmp_path,'status').returncode==0

def test_verify_drift_exit_two(tmp_path):
    (tmp_path/'source.jsonl').write_text('{"id":"1","project_id":"p","timestamp":"2025-01-01","output_tokens":1}\n')
    (tmp_path/'target.jsonl').write_text('{"id":"1","project_id":"p","timestamp":"2025-01-01","output_tokens":2}\n')
    p=run(tmp_path,'--fixtures',str(tmp_path),'verify','--levels','V1,V2,V3,V4')
    assert p.returncode==2
