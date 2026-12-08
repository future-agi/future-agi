package clickhouse25exporter

import (
	"context"
	"testing"
)

func TestProjectVersionColumnComesFromResolvedStampOnly(t *testing.T) {
	const id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
	for stamp, want := range map[string]any{id: id, "": nil, "not-a-uuid": nil} {
		traces := buildOTLPSpan()
		attrs := traces.ResourceSpans().At(0).Resource().Attributes()
		attrs.PutStr("project_version_id", id) // raw SDK input is never promoted
		if stamp != "" {
			attrs.PutStr("fi.project_version_id", stamp)
		}
		rows, batch, err := ConvertWithIdentities(context.Background(), traces, nil)
		if err != nil || len(rows) != 1 {
			t.Fatalf("convert: rows=%d err=%v", len(rows), err)
		}
		if rows[0]["project_version_id"] != want {
			t.Errorf("stamp %q: span project_version_id = %v, want %v", stamp, rows[0]["project_version_id"], want)
		}
		if got := batch.Traces(); want != nil && (len(got) != 1 || got[0].ProjectVersionID != id) {
			t.Errorf("stamp %q: root trace did not carry the version", stamp)
		}
	}
}
