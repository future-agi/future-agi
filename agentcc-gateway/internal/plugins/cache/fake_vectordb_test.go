package cache

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"sort"
	"strconv"
	"strings"
	"sync"
	"testing"
)

type fakeTrajectDB struct {
	mu      sync.Mutex
	rows    []map[string]any
	queries []string
	ddl     string
	srv     *httptest.Server
}

func newFakeTrajectDB(t *testing.T) *fakeTrajectDB {
	f := &fakeTrajectDB{}
	f.srv = httptest.NewServer(http.HandlerFunc(f.serve))
	t.Cleanup(f.srv.Close)
	return f
}

func (f *fakeTrajectDB) serve(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	q := r.URL.Query().Get("query")
	f.queries = append(f.queries, q)
	if strings.HasPrefix(q, "CREATE TABLE") {
		f.ddl = q
		w.WriteHeader(http.StatusOK)
		return
	}
	if strings.HasPrefix(q, "OPTIMIZE TABLE") {
		w.WriteHeader(http.StatusOK)
		return
	}
	if strings.HasPrefix(q, "INSERT INTO") {
		dec := json.NewDecoder(r.Body)
		for {
			var row map[string]any
			err := dec.Decode(&row)
			if err == io.EOF {
				break
			}
			if err != nil {
				http.Error(w, err.Error(), http.StatusBadRequest)
				return
			}
			f.rows = append(f.rows, row)
		}
		w.WriteHeader(http.StatusOK)
		return
	}
	if !strings.HasPrefix(q, "SELECT") {
		w.WriteHeader(http.StatusOK)
		return
	}
	if strings.Contains(q, "count()") {
		var count int
		for _, row := range f.latestRows() {
			if float64(row["expires_at"].(float64)) > parseInt(r.URL.Query().Get("param_now_unix")) && row["is_deleted"].(float64) == 0 {
				count++
			}
		}
		writeCompact(w, [][]any{{strconv.Itoa(count)}})
		return
	}
	scope, model, token := r.URL.Query().Get("param_scope"), r.URL.Query().Get("param_model"), r.URL.Query().Get("param_token")
	now := parseInt(r.URL.Query().Get("param_now_unix"))
	for _, row := range f.latestRows() {
		if row["cache_scope"] == scope && row["model"] == model && row["cache_entity_sig"] == token && float64(row["expires_at"].(float64)) > now && row["is_deleted"].(float64) == 0 {
			writeCompact(w, [][]any{{row["cache_scope"], row["model"], row["cache_entity_sig"], row["response_json"]}})
			return
		}
	}
	writeCompact(w, [][]any{})
}

func parseInt(s string) float64 {
	n, _ := strconv.ParseFloat(s, 64)
	return n
}

func (f *fakeTrajectDB) latestRows() []map[string]any {
	latest := map[string]map[string]any{}
	for _, row := range f.rows {
		key := row["cache_scope"].(string) + "\x00" + row["model"].(string) + "\x00" + row["cache_entity_sig"].(string) + "\x00" + row["entry_id"].(string)
		if old, ok := latest[key]; !ok || old["_version"].(float64) < row["_version"].(float64) {
			latest[key] = row
		}
	}
	out := make([]map[string]any, 0, len(latest))
	for _, row := range latest {
		out = append(out, row)
	}
	sort.Slice(out, func(i, j int) bool { return out[i]["entry_id"].(string) < out[j]["entry_id"].(string) })
	return out
}

func writeCompact(w http.ResponseWriter, rows [][]any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(rows)
}
