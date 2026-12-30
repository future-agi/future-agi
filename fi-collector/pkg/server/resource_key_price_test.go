package server

import (
	"context"
	"strings"
	"testing"

	chexp "github.com/future-agi/future-agi/fi-collector/exporter/clickhouse25exporter"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// A resource key that is not valid UTF-8 is stored as a new, longer string;
// the final-shape price covers it. A valid key is shared with the request and
// adds nothing.
func TestFinalShapePricesInvalidResourceKeys(t *testing.T) {
	const size = 4 << 10
	for _, tc := range []struct {
		name    string
		key     string
		rebuilt bool
	}{
		{"invalid", strings.Repeat("\xff", size), true},
		{"valid", strings.Repeat("k", size), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			td := ptrace.NewTraces()
			rs := td.ResourceSpans().AppendEmpty()
			rs.Resource().Attributes().PutStr(tc.key, "v")
			rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
			shape, err := scanPreparedTraces(td)
			if err != nil {
				t.Fatal(err)
			}
			if !tc.rebuilt {
				if shape.hotCopyBytes != 0 {
					t.Errorf("priced %d bytes of copies, want none", shape.hotCopyBytes)
				}
				return
			}
			rows, _, err := chexp.ConvertWithIdentities(context.Background(), td, nil)
			if err != nil || len(rows) != 1 {
				t.Fatalf("convert: %d rows, %v", len(rows), err)
			}
			var stored int64
			for key := range rows[0]["resource_attrs"].(map[string]any) {
				stored += int64(len(key))
			}
			if stored != 3*size || shape.hotCopyBytes < stored {
				t.Errorf("stored keys take %d bytes (want %d), priced %d", stored, 3*size, shape.hotCopyBytes)
			}
		})
	}
}
