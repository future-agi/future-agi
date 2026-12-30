import json
from futureagi_migrate.rollback import export_reverse_delta
class Reader:
    def rows_after(self,t,table=None): return [{'id':'x','ingested_at_ns':t+1,'metadata_json':'{"k":"v"}','vector':[1.0,2.0]}]
def test_reverse_delta_receipt(tmp_path):
    r=export_reverse_delta(Reader(),t_cut_ns=10,tables=['spans'],output_dir=tmp_path)
    assert r.verified and r.rows==1 and r.dry_run
    assert json.loads((tmp_path/'rollback_receipt.json').read_text())['verified']
