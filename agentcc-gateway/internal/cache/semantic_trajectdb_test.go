package cache

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

type trajectDBTestServer struct {
	mu      sync.Mutex
	queries []string
	params  []map[string]string
	bodies  [][]byte
	server  *httptest.Server
}

func newTrajectDBTestServer(t *testing.T) *trajectDBTestServer {
	s := &trajectDBTestServer{}
	s.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.mu.Lock()
		defer s.mu.Unlock()
		if r.Header.Get("Authorization") != "Bearer secret" {
			http.Error(w, "missing bearer authorization", http.StatusUnauthorized)
			return
		}
		q := r.URL.Query().Get("query")
		s.queries = append(s.queries, q)
		s.params = append(s.params, map[string]string{
			"database":       r.URL.Query().Get("database"),
			"readonly":       r.URL.Query().Get("readonly"),
			"default_format": r.URL.Query().Get("default_format"),
			"scope":          r.URL.Query().Get("param_scope"),
			"model":          r.URL.Query().Get("param_model"),
			"token":          r.URL.Query().Get("param_token"),
		})
		body, _ := io.ReadAll(r.Body)
		s.bodies = append(s.bodies, body)
		w.Header().Set("Content-Type", "application/json")
		switch {
		case strings.HasPrefix(q, "SELECT count()"):
			_, _ = w.Write([]byte(`[[1]]`))
		case strings.HasPrefix(q, "SELECT"):
			scope := r.URL.Query().Get("param_scope")
			model := r.URL.Query().Get("param_model")
			token := r.URL.Query().Get("param_token")
			row := [][]string{{scope, model, token, `{"id":"answer"}`}}
			encoded, _ := json.Marshal(row)
			_, _ = w.Write(encoded)
		default:
			w.WriteHeader(http.StatusOK)
		}
	}))
	t.Cleanup(s.server.Close)
	return s
}

func TestTrajectDBBackendDDLAuthAndLifecycle(t *testing.T) {
	s := newTrajectDBTestServer(t)
	b, err := NewTrajectDBBackend(s.server.URL, "cache_db", "agentcc_semantic_cache", "secret", time.Second)
	if err != nil {
		t.Fatal(err)
	}
	got := b.Search("scope", "hello", "model|ctx=partition")
	if got == nil || got.ID != "answer" {
		t.Fatalf("Search() = %#v, want answer", got)
	}
	b.Set("scope", "entry", "hello", "model|ctx=partition", &models.ChatCompletionResponse{ID: "answer"}, time.Minute)
	if got := b.Len(); got != 1 {
		t.Fatalf("Len() = %d, want 1", got)
	}
	if err := b.Delete("scope", "entry", "hello", "model|ctx=partition"); err != nil {
		t.Fatal(err)
	}
	if err := b.Compact(); err != nil {
		t.Fatal(err)
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.queries) < 5 || !strings.Contains(s.queries[0], "Nullable(Vector(256))") ||
		!strings.Contains(s.queries[0], "allow_experimental_replacing_merge_with_cleanup = 1") ||
		!strings.Contains(s.queries[0], "ENGINE = ReplacingMergeTree(_version)") ||
		!strings.Contains(s.queries[0], "ORDER BY (cache_scope, model, cache_entity_sig)") ||
		strings.Contains(s.queries[0], "entry_id         String") {
		t.Fatalf("DDL query missing required schema: %v", s.queries)
	}
	if got := s.params[1]; got["database"] != "cache_db" || got["readonly"] != "2" ||
		got["default_format"] != "JSONCompact" || got["scope"] != "scope" ||
		got["model"] != "model|ctx=partition" || got["token"] != TextToken("hello") {
		t.Fatalf("parameterized request metadata = %#v", got)
	}
	for _, body := range s.bodies {
		if len(body) == 0 {
			continue
		}
		if strings.Contains(string(body), "entry_id") {
			var row map[string]any
			if err := json.Unmarshal(bytesTrimSpace(body), &row); err != nil {
				t.Fatalf("invalid JSONEachRow body: %v", err)
			}
			if row["embedding"] != nil {
				t.Fatalf("embedding = %v, want JSON null", row["embedding"])
			}
		}
	}
}

// TestTrajectDBLiveIntegration is opt-in because it requires a running
// TrajectDB process. Set TRAJECTDB_LIVE_URL to its ClickHouse HTTP endpoint
// (for example, http://127.0.0.1:14404) to exercise the real v1.14.2 wire
// protocol and custom-table implementation.
func TestTrajectDBLiveIntegration(t *testing.T) {
	baseURL := strings.TrimSpace(os.Getenv("TRAJECTDB_LIVE_URL"))
	if baseURL == "" {
		t.Skip("TRAJECTDB_LIVE_URL unset")
	}
	apiKey := os.Getenv("TRAJECTDB_LIVE_API_KEY")
	b, err := NewTrajectDBBackend(baseURL, "default", "agentcc_semantic_cache", apiKey, 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}

	suffix := strconv.FormatInt(time.Now().UnixNano(), 10)
	scope := "live-" + suffix
	model := "live-model-" + suffix
	text := "live exact " + suffix
	key := "live-key-" + suffix
	b.Set(scope, key, text, model, &models.ChatCompletionResponse{ID: "live-answer"}, time.Minute)
	if got := b.Search(scope, text, model); got == nil || got.ID != "live-answer" {
		t.Fatalf("exact live lookup = %#v", got)
	}

	// Insert a real Vector(256) row through the same append-only transport.
	vector := make([]float32, 256)
	vector[0] = 1
	cosineKey := "cosine-key-" + suffix
	cosineToken := TextToken("cosine " + suffix)
	cosineRow := b.row(scope, cosineKey, cosineToken, model, `{"id":"cosine-answer"}`, time.Now().Add(time.Minute).Unix(), 0)
	cosineRow["embedding"] = vector
	cosineRow["_version"] = b.nextVersion()
	raw, err := json.Marshal(cosineRow)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := b.exec("INSERT INTO agentcc_semantic_cache FORMAT JSONEachRow", nil, append(raw, '\n')); err != nil {
		t.Fatalf("insert cosine row: %v", err)
	}

	q := `SELECT cache_entity_sig, cosineDistance(embedding, {qvec:Array(Float32)}) AS distance
FROM agentcc_semantic_cache
WHERE cache_scope = {scope:String}
  AND model = {model:String}
  AND embedding IS NOT NULL
ORDER BY distance ASC
LIMIT 1 FORMAT JSONCompact`
	rows, err := b.queryRows(q, map[string]string{
		"scope": scope,
		"model": model,
		"qvec":  stringMustJSON(vector),
	})
	if err != nil {
		t.Fatalf("cosine query: %v", err)
	}
	if len(rows) != 1 || len(rows[0]) != 2 {
		t.Fatalf("cosine rows = %v", rows)
	}
	var gotToken string
	if err := json.Unmarshal(rows[0][0], &gotToken); err != nil {
		t.Fatal(err)
	}
	if gotToken != cosineToken {
		t.Fatalf("cosine token = %q, want %q", gotToken, cosineToken)
	}

	// Expired rows are excluded by the application-level Unix timestamp
	// predicate, independently of background TTL compaction.
	expiredKey := "expired-key-" + suffix
	expiredToken := TextToken("expired " + suffix)
	expiredRow := b.row(scope, expiredKey, expiredToken, model, `{"id":"expired"}`, time.Now().Add(-time.Minute).Unix(), 0)
	if err := insertTrajectDBTestRow(b, expiredRow); err != nil {
		t.Fatal(err)
	}
	if got := b.Search(scope, "expired "+suffix, model); got != nil {
		t.Fatalf("expired lookup = %#v", got)
	}

	if err := b.Delete(scope, key, text, model); err != nil {
		t.Fatal(err)
	}
	if got := b.Search(scope, text, model); got != nil {
		t.Fatalf("tombstone lookup = %#v", got)
	}
	if err := b.Delete(scope, cosineKey, "cosine "+suffix, model); err != nil {
		t.Fatalf("cosine cleanup tombstone: %v", err)
	}
	if err := b.Compact(); err != nil {
		t.Fatalf("compact: %v", err)
	}
}

func insertTrajectDBTestRow(b *TrajectDBBackend, row map[string]interface{}) error {
	raw, err := json.Marshal(row)
	if err != nil {
		return err
	}
	_, err = b.exec("INSERT INTO agentcc_semantic_cache FORMAT JSONEachRow", nil, append(raw, '\n'))
	return err
}

func stringMustJSON(value interface{}) string {
	raw, err := json.Marshal(value)
	if err != nil {
		panic(err)
	}
	return string(raw)
}

func bytesTrimSpace(b []byte) []byte { return []byte(strings.TrimSpace(string(b))) }
