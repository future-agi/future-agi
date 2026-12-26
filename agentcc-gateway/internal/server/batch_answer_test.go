package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// batchAnswer is what a get of b answers.
func batchAnswer(t *testing.T, b *batch.Batch) []byte {
	t.Helper()
	w := httptest.NewRecorder()
	writeBatch(w, httptest.NewRequest(http.MethodGet, "/", nil), b, nil, writeBatchLookupError)
	if w.Code != http.StatusOK {
		t.Fatalf("the batch reads %d: %s", w.Code, w.Body)
	}
	return w.Body.Bytes()
}

func resultsOf(t *testing.T, b *batch.Batch) (results []string) {
	t.Helper()
	if _, _, err := b.EachResult(t.Context(), func(text []byte) error {
		results = append(results, string(text))
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	return results
}

// batchReplica is a gateway that shares its batches in Redis, or keeps them in
// memory without a client. Its provider answers "size N" with N characters, a
// few of which JSON escapes, and refuses "refuse".
func batchReplica(t *testing.T, client *redisstate.Client, prefix string, configure ...func(*config.Config)) *Server {
	t.Helper()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		size := 0
		if _, after, ok := bytes.Cut(body, []byte("size ")); ok {
			_, _ = fmt.Sscanf(string(after), "%d", &size)
		}
		w.Header().Set("Content-Type", "application/json")
		if size == 0 {
			w.WriteHeader(http.StatusBadRequest)
			_, _ = io.WriteString(w, `{"error":{"message":"refused","type":"invalid_request_error"}}`)
			return
		}
		content, _ := json.Marshal("<a & \"b\"> é " + strings.Repeat("x", size))
		_, _ = fmt.Fprintf(w, `{"id":"c-1","object":"chat.completion","created":1,"model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":%s},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":5,"total_tokens":8}}`, content)
	}))
	t.Cleanup(upstream.Close)
	srv, _ := newSharedStoreReplica(t, upstream.URL, client, prefix, configure...)
	return srv
}

func submitBatch(t *testing.T, srv *Server, contents ...string) (id string) {
	t.Helper()
	requests := make([]string, len(contents))
	for i, content := range contents {
		requests[i] = fmt.Sprintf(`{"model":"gpt-4o","messages":[{"role":"user","content":%q}]}`, content)
	}
	w := doReplicaHTTP(srv, http.MethodPost, "/v1/batches", replicaOwnerToken, strings.NewReader(`{"max_concurrency":4,"requests":[`+strings.Join(requests, ",")+`]}`), nil)
	var accepted struct {
		ID string `json:"batch_id"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &accepted); err != nil || accepted.ID == "" {
		t.Fatalf("submit: %d %s", w.Code, w.Body)
	}
	// Large answers take long on a slow machine, so the limit is for each item.
	done, deadline := 0, time.Now().Add(20*time.Second)
	for ; ; time.Sleep(20 * time.Millisecond) {
		w := doReplicaHTTP(srv, http.MethodGet, "/v1/batches/"+accepted.ID, replicaOwnerToken, nil, nil)
		if bytes.Contains(w.Body.Bytes(), []byte(`"summary":`)) {
			return accepted.ID
		}
		if b, ok := srv.batchProcessor.Get(accepted.ID); ok && b.CompletedCount()+b.FailedCount() > done {
			done, deadline = b.CompletedCount()+b.FailedCount(), time.Now().Add(20*time.Second)
		}
		if time.Now().After(deadline) {
			t.Fatalf("no item ended for 20 s after %d of %d: %d %.300s", done, len(contents), w.Code, w.Body)
		}
	}
}

func batchRedis(t *testing.T) (*redisstate.Client, string) {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR required")
	}
	return batchtest.RedisNamespace(t, addr)
}

// The answer is what encoding all of it at once gives: the same keys in the
// same order, the same escapes, the newline at the end.
func TestABatchAnswerSentInStepsIsOneJSONDocument(t *testing.T) {
	client, prefix := batchRedis(t)
	for name, client := range map[string]*redisstate.Client{"redis": client, "memory": nil} {
		t.Run(name, func(t *testing.T) {
			srv := batchReplica(t, client, prefix)
			id := submitBatch(t, srv, "size 700000", "refuse", "size 700000", "size 10", "size 700000")
			for _, tc := range []struct {
				path, token string
				keys        []string
			}{
				{"/v1/batches/", replicaOwnerToken, []string{"batch_id", "completed_at", "created_at", "expires_at", "id", "key_id", "max_concurrency", "object", "org_id", "results", "status", "summary", "total"}},
				{"/-/batches/", replicaAdminToken, []string{"batch_id", "completed_at", "created_at", "expires_at", "key_id", "max_concurrency", "org_id", "results", "status", "summary", "total"}},
			} {
				w := doReplicaHTTP(srv, http.MethodGet, tc.path+id+"?org_id=alpha", tc.token, nil, nil)
				got := w.Body.Bytes()
				if w.Code != http.StatusOK || w.Header().Get("Content-Type") != "application/json" {
					t.Fatalf("%s: %d %s %.300s", tc.path, w.Code, w.Header(), got)
				}
				var fields map[string]json.RawMessage
				if err := json.Unmarshal(got, &fields); err != nil {
					t.Fatalf("%s: %v", tc.path, err)
				}
				var whole bytes.Buffer
				if err := json.NewEncoder(&whole).Encode(fields); err != nil {
					t.Fatal(err)
				}
				if !bytes.Equal(got, whole.Bytes()) {
					t.Errorf("%s: the answer differs from one that is encoded at once", tc.path)
				}
				keys := make([]string, 0, len(fields))
				for key := range fields {
					keys = append(keys, key)
				}
				slices.Sort(keys)
				if !slices.Equal(keys, tc.keys) {
					t.Errorf("%s: keys %v, want %v", tc.path, keys, tc.keys)
				}
				var results []batch.Result
				if err := json.Unmarshal(fields["results"], &results); err != nil || len(results) != 5 {
					t.Fatalf("%s: %d results, %v", tc.path, len(results), err)
				}
				var again bytes.Buffer
				if err := json.NewEncoder(&again).Encode(results); err != nil {
					t.Fatal(err)
				}
				if !bytes.Equal(bytes.TrimSpace(again.Bytes()), fields["results"]) {
					t.Errorf("%s: a result differs from its own encoding", tc.path)
				}
				for i, r := range results {
					if want := map[bool]string{true: "error", false: "success"}[i == 1]; r.Index != i || r.Status != want {
						t.Errorf("%s: result %d has index %d and status %s, want %s", tc.path, i, r.Index, r.Status, want)
					}
				}
				var summary batch.Summary
				if err := json.Unmarshal(fields["summary"], &summary); err != nil || summary.Completed != 4 || summary.Failed != 1 || summary.TotalOutputTokens != 20 || string(fields["status"]) != `"completed"` {
					t.Errorf("%s: status %s, summary %s, %v", tc.path, fields["status"], fields["summary"], err)
				}
			}
		})
	}
}

// startRead asks a listening gateway for a batch and reads the first bytes only.
func startRead(t *testing.T, url, id string) *http.Response {
	t.Helper()
	r, err := http.NewRequestWithContext(t.Context(), http.MethodGet, url+"/v1/batches/"+id, nil)
	if err != nil {
		t.Fatal(err)
	}
	r.Header.Set("Authorization", "Bearer "+replicaOwnerToken)
	resp, err := (&http.Client{Transport: &http.Transport{DisableKeepAlives: true}}).Do(r)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = resp.Body.Close() })
	if _, err := io.ReadFull(resp.Body, make([]byte, 100)); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("the read did not start: %d, %v", resp.StatusCode, err)
	}
	return resp
}

func largeBatch(t *testing.T, srv *Server) (id string) {
	t.Helper()
	return submitBatch(t, srv, slices.Repeat([]string{"size 1000000"}, 24)...)
}

func TestAClientSeesThatABatchAnswerWasCut(t *testing.T) {
	client, prefix := batchRedis(t)
	srv := batchReplica(t, client, prefix, func(cfg *config.Config) { cfg.Server.MaxInFlight = 4 })
	listener := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(listener.Close)
	id := largeBatch(t, srv)
	var cut []*http.Response
	for range 4 {
		cut = append(cut, startRead(t, listener.URL, id))
	}
	keys, err := client.Redis().Keys(context.Background(), prefix+"*"+id+"*").Result()
	if err != nil || len(keys) == 0 {
		t.Fatalf("keys of the batch: %v, %v", keys, err)
	}
	if err := client.Redis().Del(context.Background(), keys...).Err(); err != nil {
		t.Fatal(err)
	}
	for _, resp := range cut {
		if n, err := io.Copy(io.Discard, resp.Body); err == nil {
			t.Errorf("the answer ended after %d bytes as if it was whole", n)
		}
	}
	listener.Close() // waits until the handlers have ended
	if w := doReplicaHTTP(srv, http.MethodGet, "/v1/batches", replicaOwnerToken, nil, nil); w.Code != http.StatusOK || srv.inFlight != 0 {
		t.Errorf("after it, the next call answers %d and %d calls count as running: %s", w.Code, srv.inFlight, w.Body)
	}
}

func TestSlowClientsKeepNoPlaceFromAnotherRead(t *testing.T) {
	client, prefix := batchRedis(t)
	srv := batchReplica(t, client, prefix)
	listener := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(listener.Close)
	id := largeBatch(t, srv)
	for range 6 {
		startRead(t, listener.URL, id)
	}
	time.Sleep(200 * time.Millisecond)
	began := time.Now()
	w := doReplicaHTTP(srv, http.MethodGet, "/v1/batches/"+id, replicaOwnerToken, nil, nil)
	if w.Code != http.StatusOK || !bytes.Contains(w.Body.Bytes(), []byte(`"summary":`)) || time.Since(began) > 30*time.Second {
		t.Errorf("beside slow clients the read answers %d after %s: %.300s", w.Code, time.Since(began), w.Body)
	}
}

// A client gets the seconds after the longest time of a request for its answer.
func TestABatchAnswerMayEndAfterTheTimeOfTheRequest(t *testing.T) {
	client, prefix := batchRedis(t)
	srv := batchReplica(t, client, prefix, func(cfg *config.Config) {
		cfg.Server.DefaultRequestTimeout, cfg.Server.MaxRequestTimeout = 3*time.Second, 3*time.Second
	})
	listener := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(listener.Close)
	resp := startRead(t, listener.URL, largeBatch(t, srv))
	time.Sleep(3500 * time.Millisecond)
	if n, err := io.Copy(io.Discard, resp.Body); err != nil || n < 24_000_000 {
		t.Errorf("the client got %d bytes: %v", n, err)
	}
}

// The longest time of a request is the limit of the whole answer, with some
// seconds for the last bytes.
func TestAnAnswerThatNobodyReadsEnds(t *testing.T) {
	client, prefix := batchRedis(t)
	srv := batchReplica(t, client, prefix, func(cfg *config.Config) {
		cfg.Server.DefaultRequestTimeout, cfg.Server.MaxRequestTimeout = 3*time.Second, 3*time.Second
	})
	id := largeBatch(t, srv)
	ended := make(chan struct{})
	listener := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer close(ended)
		srv.httpServer.Handler.ServeHTTP(w, r)
	}))
	t.Cleanup(listener.Close)
	resp := startRead(t, listener.URL, id)
	select {
	case <-ended:
	case <-time.After(30 * time.Second):
		t.Fatal("the answer still waits for its client")
	}
	if n, err := io.Copy(io.Discard, resp.Body); err == nil {
		t.Errorf("the answer ended after %d bytes as if it was whole", n)
	}
}
