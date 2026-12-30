package chwriter

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"sync"
	"testing"
)

// repeatsKey reports whether a JSON object repeats one of its keys.
func repeatsKey(object []byte) (bool, error) {
	dec := json.NewDecoder(bytes.NewReader(object))
	if _, err := dec.Token(); err != nil {
		return false, err
	}
	seen := map[string]bool{}
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return false, err
		}
		key, _ := tok.(string)
		if seen[key] {
			return true, nil
		}
		seen[key] = true
		var value json.RawMessage
		if err := dec.Decode(&value); err != nil {
			return false, err
		}
	}
	return false, nil
}

// jsonColumnCH is a stub ClickHouse with a JSON column, resource_attrs: it
// refuses an insert with a row that repeats a key there, unless the insert
// sets type_json_skip_duplicated_paths=1. It records the ids of the rows it
// takes.
type jsonColumnCH struct {
	mu    sync.Mutex
	taken []string
}

func (c *jsonColumnCH) serve(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	var ids []string
	for _, line := range bytes.Split(bytes.TrimSpace(body), []byte("\n")) {
		var row struct {
			ID    string          `json:"id"`
			Attrs json.RawMessage `json:"resource_attrs"`
		}
		if err := json.Unmarshal(line, &row); err != nil {
			http.Error(w, "Code: 27. DB::Exception: not JSONEachRow", http.StatusBadRequest)
			return
		}
		repeated, err := repeatsKey(row.Attrs)
		if err != nil {
			http.Error(w, "Code: 27. DB::Exception: resource_attrs is not an object", http.StatusBadRequest)
			return
		}
		if repeated && r.URL.Query().Get("type_json_skip_duplicated_paths") != "1" {
			http.Error(w, "Code: 117. DB::Exception: Cannot insert data into JSON column: Duplicate path found during parsing JSON object", http.StatusBadRequest)
			return
		}
		ids = append(ids, row.ID)
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.taken = append(c.taken, ids...)
}

// A row that repeats a key in a JSON column does not cost the rows of other
// organizations in its insert, with one insert at a time or several.
func TestRepeatedJSONPathKeepsOtherOrganizationsRows(t *testing.T) {
	for _, concurrent := range []int{1, 3} {
		for _, strict := range []bool{false, true} {
			t.Run(fmt.Sprintf("concurrent=%d/strict=%v", concurrent, strict), func(t *testing.T) {
				ch := &jsonColumnCH{}
				w, _ := newStubWriter(t, ch.serve, "")
				w.SetMaxInsertBytes(256) // a few rows an insert
				w.SetMaxConcurrentInserts(concurrent)
				rows := make([]map[string]any, 12)
				var want []string
				for i := range rows {
					id := fmt.Sprintf("row-%02d", i)
					attrs := map[string]any{"service.name": "svc"}
					if i%5 == 1 {
						attrs = map[string]any{"\xff": "a", "\xfe": "b"} // both are written as "\ufffd"
					}
					rows[i] = map[string]any{"id": id, "org_id": fmt.Sprintf("org-%d", i%2), "resource_attrs": attrs}
					want = append(want, id)
				}
				confirmed, _, err := w.InsertConfirmedWith(context.Background(), rows, InsertOptions{StrictColumns: strict})
				if err != nil {
					t.Fatal(err)
				}
				if slices.Contains(confirmed, false) {
					t.Errorf("confirmed %v, want every row", confirmed)
				}
				ch.mu.Lock()
				defer ch.mu.Unlock()
				slices.Sort(ch.taken)
				if !slices.Equal(ch.taken, want) {
					t.Errorf("stored %v, want %v", ch.taken, want)
				}
				if lines := deadLetterLines(t, w.cfg.DeadLetterFile); len(lines) != 0 {
					t.Errorf("%d rows dead-lettered, want none", len(lines))
				}
			})
		}
	}
}

// Both span insert URLs carry the setting once, with and without async_insert.
func TestSpanInsertURLsSkipDuplicatedPaths(t *testing.T) {
	for _, async := range []bool{false, true} {
		cfg := mkConfig(t, "http://localhost:8123")
		cfg.AsyncInsert = async
		w, err := New(cfg)
		if err != nil {
			t.Fatal(err)
		}
		for _, target := range []string{w.url, w.strictURL} {
			u, err := url.Parse(target)
			if err != nil {
				t.Fatal(err)
			}
			if got := u.Query()["type_json_skip_duplicated_paths"]; !slices.Equal(got, []string{"1"}) {
				t.Errorf("async=%v: type_json_skip_duplicated_paths = %v in %s, want 1", async, got, target)
			}
		}
		if !strings.HasPrefix(w.strictURL, w.url) {
			t.Errorf("strict URL %s does not extend %s", w.strictURL, w.url)
		}
		if err := w.Close(); err != nil {
			t.Error(err)
		}
	}
}
