package main

import (
	"context"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"testing"
)

// Every replay insert keeps the first value of a path repeated in a JSON
// column, instead of failing the batch, and keeps its other settings.
func TestReplayInsertsSkipDuplicatedPaths(t *testing.T) {
	for _, tc := range []struct {
		name, table, skip string
		strict            bool
	}{
		{"inline spans", "spans", "1", false},
		{"pointer spans", "spans", "0", true},
		{"curated", "traces", "1", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			queries := make(chan url.Values, 1)
			srv := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				queries <- r.URL.Query()
			}))
			defer srv.Close()
			ch, err := newClickHouse(options{chURL: srv.URL, database: "default"},
				filepath.Join(t.TempDir(), "remainder"), slog.New(slog.NewTextHandler(io.Discard, nil)))
			if err != nil {
				t.Fatal(err)
			}
			if err := ch.insert(context.Background(), tc.table, []map[string]any{{"id": "a"}}, tc.strict); err != nil {
				t.Fatal(err)
			}
			q := <-queries
			for setting, want := range map[string]string{
				"type_json_skip_duplicated_paths":  "1",
				"input_format_skip_unknown_fields": tc.skip,
				"input_format_null_as_default":     "1",
			} {
				if got := q.Get(setting); got != want {
					t.Errorf("%s = %q, want %q", setting, got, want)
				}
			}
		})
	}
}
