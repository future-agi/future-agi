package chwriter

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"net/http/httptest"
	"testing"

	"golang.org/x/sync/semaphore"
)

// In a pointer batch refused under HoldSchemaRefusals with no
// InsertOptions.DeadLetterRow, the unencodable row is already dead-lettered in
// pointer form (pointer columns, no inline content) and is not held, while its
// siblings are held to be resent inline. The spans drain sets DeadLetterRow,
// so its lines are inline copies; the README warns operators about pointer-form
// lines. This pins the writer's behaviour without the option.
func TestUnencodablePointerRowStaysPointerFormWhenBatchRefused(t *testing.T) {
	for _, concurrent := range []bool{false, true} {
		t.Run(fmt.Sprintf("concurrent=%v", concurrent), func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				w.Header().Set("X-ClickHouse-Exception-Code", "117")
				http.Error(w, "Code: 117. DB::Exception: Unknown field found while parsing JSONEachRow format: payload_envelope: (at row 1)", http.StatusBadRequest)
			}))
			defer srv.Close()
			cfg := mkConfig(t, srv.URL)
			w, err := New(cfg)
			if err != nil {
				t.Fatal(err)
			}
			defer w.Close()
			w.SetLogger(slog.New(slog.NewTextHandler(io.Discard, nil)))
			w.SetMaxInsertBytes(1)
			if concurrent {
				w.inserts = semaphore.NewWeighted(1)
			}
			rows := []map[string]any{
				{"id": "a", "cost": math.NaN(), "payload_envelope": "env-a"},
				{"id": "b", "payload_envelope": "env-b"},
				{"id": "c", "payload_envelope": "env-c"},
			}
			confirmed, held, err := w.InsertConfirmedWith(context.Background(), rows, InsertOptions{StrictColumns: true, HoldSchemaRefusals: true})
			if !IsSchemaMismatch(err) {
				t.Fatalf("the refusal must still be returned: %v", err)
			}
			if fmt.Sprint(confirmed) != "[false false false]" || fmt.Sprint(held) != "[false true true]" {
				t.Fatalf("confirmed %v held %v", confirmed, held)
			}
			lines := deadLetterLines(t, cfg.DeadLetterFile)
			if len(lines) != 1 || lines[0]["id"] != "a" {
				t.Fatalf("dead-letter lines %v, want only the unencodable row", lines)
			}
			if lines[0]["payload_envelope"] != "env-a" {
				t.Errorf("dead-letter line %v lost its pointer column", lines[0])
			}
			if _, ok := lines[0]["input"]; ok {
				t.Errorf("dead-letter line %v carries inline content, want pointer form", lines[0])
			}
		})
	}
}
