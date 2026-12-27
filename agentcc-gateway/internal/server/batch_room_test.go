package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type noBatchBody struct{ t *testing.T }

func (b noBatchBody) Read([]byte) (int, error) {
	b.t.Error("the body was read")
	return 0, errors.New("the body was read")
}

func roomBatch(texts ...int) string {
	items := make([]string, len(texts))
	for i, n := range texts {
		items[i] = `{"model":"gpt-4o-mini","messages":[{"role":"user","content":"` + strings.Repeat("a", n) + `"}]}`
	}
	return `{"requests":[` + strings.Join(items, ",") + `]}`
}

// Both routes that take a batch: it holds its room while it is open, its items run in it,
// and the next one is told to come later until it has ended.
func TestAnOpenBatchHoldsRoom(t *testing.T) {
	for _, route := range []string{"/v1/batches", "/-/batches"} {
		t.Run(route, func(t *testing.T) {
			up := newClusterUpstream(t)
			srv := newDelegated733Server(t, func(cfg *config.Config) {
				cfg.Server.MaxInFlightBodyBytes, cfg.Server.MaxOrgInFlightBodyBytes = 200<<10, 50<<10
				cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.url + "/v1", APIKey: "sk-test", APIFormat: "openai", Models: []string{"gpt-4o-mini"}}
			})
			prepareBatch733(t, srv)
			_, key := srv.keyStore.Create("batches", "owner", nil, nil, map[string]string{"org_id": delegated733Org})
			send := func(body string, length int64, from io.Reader) *httptest.ResponseRecorder {
				r := httptest.NewRequest(http.MethodPost, route, from)
				r.ContentLength = length
				if route == "/-/batches" {
					signBatch733(srv, r, body)
				} else {
					r.Header.Set("Authorization", "Bearer "+key)
				}
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, r)
				return w
			}
			submit := func(body string, chunked bool) *httptest.ResponseRecorder {
				length := int64(len(body))
				if chunked {
					length = -1
				}
				return send(body, length, strings.NewReader(body))
			}
			refused := func(what string, w *httptest.ResponseRecorder) {
				t.Helper()
				if w.Code != http.StatusServiceUnavailable || w.Header().Get("Retry-After") != "30" || !strings.Contains(w.Body.String(), "server_overloaded") {
					t.Errorf("%s = %d, Retry-After %q: %s, want 503 server_overloaded with 30", what, w.Code, w.Header().Get("Retry-After"), w.Body)
				}
			}

			// Larger than the part of all batches, and its item than what is left.
			if w := submit(roomBatch(150<<10), false); w.Code != http.StatusAccepted {
				t.Fatalf("a batch alone = %d %s", w.Code, w.Body)
			}
			up.awaitArrival(t, "the item of the open batch")

			refused("a declared length", send("", 1<<10, noBatchBody{t}))
			refused("a chunked batch", submit(roomBatch(10), true))

			up.releaseAll()
			for end := time.Now().Add(clusterWait); ; time.Sleep(5 * time.Millisecond) {
				w := submit(roomBatch(10), true)
				if w.Code == http.StatusAccepted {
					break
				}
				if time.Now().After(end) {
					t.Fatalf("after the end of the batch = %d %s", w.Code, w.Body)
				}
			}
		})
	}
}

// How many items run at once decides how much a batch holds, and so whether another one
// has room beside it.
func TestABatchHoldsRoomForTheItemsThatRunAtOnce(t *testing.T) {
	four := roomBatch(20<<10, 20<<10, 20<<10, 20<<10)
	for atOnce, want := range map[string]int{
		`"max_concurrency":1,`:    http.StatusAccepted,
		`"max_concurrency":1000,`: http.StatusServiceUnavailable,
		``:                        http.StatusServiceUnavailable, // ten
	} {
		up := newClusterUpstream(t)
		cfg := config.DefaultConfig()
		cfg.Server.MaxInFlightBodyBytes, cfg.Server.MaxOrgInFlightBodyBytes = 200<<10, 50<<10
		srv, keys, _ := newCallerAPITestServerWith(t, up.url, cfg)
		k, key := keys.Create("batches", "owner", nil, nil, map[string]string{"org_id": "one"})
		k.KeyType = "internal" // it uses the gateway's provider
		k2, key2 := keys.Create("batches-2", "owner", nil, nil, map[string]string{"org_id": "two"})
		k2.KeyType = "internal"
		if w := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", key, "{"+atOnce+four[1:]); w.Code != http.StatusAccepted {
			t.Fatalf("a batch alone = %d %s", w.Code, w.Body)
		}
		up.awaitArrival(t, "an item of the open batch")
		if w := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", key2, `{"max_concurrency":1,`+four[1:]); w.Code != want {
			t.Errorf("beside a batch with %q = %d %s, want %d", atOnce, w.Code, w.Body, want)
		}
	}
}

// With no limit for bodies, batches hold nothing.
func TestOpenBatchesHoldNothingWithoutALimit(t *testing.T) {
	up := newClusterUpstream(t)
	cfg := config.DefaultConfig()
	cfg.Server.MaxInFlightBodyBytes = 0
	srv, keys, _ := newCallerAPITestServerWith(t, up.url, cfg)
	k, key := keys.Create("batches", "owner", nil, nil, map[string]string{"org_id": "one"})
	k.KeyType = "internal" // it uses the gateway's provider
	for range 3 {
		if w := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", key, roomBatch(1<<20)); w.Code != http.StatusAccepted {
			t.Fatalf("a batch = %d %s", w.Code, w.Body)
		}
	}
	for range 3 {
		up.awaitArrival(t, "an item of an open batch")
	}
}

// The items of a batch are measured while they are decoded. What is wrong with a body
// reads as it does for the requests alone.
func TestABatchThatDoesNotDecodeSaysWhy(t *testing.T) {
	srv, keys, _ := newCallerAPITestServer(t, startHookUpstream(t, 0).URL)
	_, key := keys.Create("batches", "owner", nil, nil, map[string]string{"org_id": "one"})
	refusal := func(body string) string {
		w := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", key, body)
		var answer struct{ Error struct{ Message string } }
		_ = json.Unmarshal(w.Body.Bytes(), &answer)
		if w.Code != http.StatusBadRequest {
			t.Errorf("%s = %d, want 400", body, w.Code)
		}
		return answer.Error.Message
	}
	// How a field is named differs between versions of encoding/json, so the words are the
	// ones for a list of plain chat requests.
	for body, reason := range map[string]string{
		`{"requests":[{"model":5}]}`:                           `must be a string, not a number.`,
		`{"requests":[{"model":"m","max_tokens":1.5}]}`:        `must be a whole number without a decimal point or exponent.`,
		`{"requests":[{"model":"m",}]}`:                        `invalid character '}'`,
		`{"requests":[5]}`:                                     `object, not a number.`,
		`{"requests":{}}`:                                      `"requests" must be an array, not an object.`,
		`{"requests":[{"model":"m"}`:                           `unexpected EOF`,
		`{"requests":[{"model":"m"}],"max_concurrency":"two"}`: `"max_concurrency" must be an integer, not a string.`,
	} {
		var plain struct {
			Requests       []*models.ChatCompletionRequest `json:"requests"`
			MaxConcurrency int                             `json:"max_concurrency"`
		}
		want := "invalid JSON: " + models.DescribeJSONError(json.NewDecoder(strings.NewReader(body)).Decode(&plain))
		if got := refusal(body); got != want || !strings.Contains(got, reason) {
			t.Errorf("%s = %q, want %q with %q", body, got, want, reason)
		}
	}
	for _, body := range []string{`{"requests":[{"model":"m"},null]}`, `{"requests":[{"model":"m"}],"requests":[null]}`} {
		if got := refusal(body); got != "requests must not contain null items" {
			t.Errorf("%s = %q", body, got)
		}
	}
}

// Two batches ask for more items at once than max_in_flight. Together they run half of it.
func TestItemsOfBatchesTakeHalfOfMaxInFlight(t *testing.T) {
	items, end := make(chan struct{}, 100), make(chan struct{})
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if strings.Contains(string(body), "aaa") { // roomBatch
			items <- struct{}{}
			<-end
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"c","object":"chat.completion","model":"slow","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
	}))
	defer up.Close()
	cfg := config.DefaultConfig()
	cfg.Server.MaxInFlight = 8
	cfg.Providers["slow"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "sk-test", APIFormat: "openai", Models: []string{"slow"}, MaxConcurrent: 8, QueueTimeout: 200 * time.Millisecond}
	srv, keys, _ := newCallerAPITestServerWith(t, up.URL, cfg)
	defer close(end) // before the server stops, which waits for the items
	keyOf := func(org string) string {
		k, key := keys.Create(org, "owner", nil, nil, map[string]string{"org_id": org})
		k.KeyType = "internal" // it uses the gateway's provider
		return key
	}
	one, two := keyOf("one"), keyOf("two")
	batch := strings.ReplaceAll(`{"max_concurrency":1000,`+roomBatch(3, 3, 3, 3, 3, 3, 3, 3, 3, 3)[1:], "gpt-4o-mini", "slow")
	for range 2 {
		if w := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", one, batch); w.Code != http.StatusAccepted {
			t.Fatalf("the batch = %d %s", w.Code, w.Body)
		}
	}
	for range 4 {
		select {
		case <-items:
		case <-time.After(clusterWait):
			t.Fatal("the batches do not run half of max_in_flight at once")
		}
	}
	for org, key := range map[string]string{"the same organization": one, "another organization": two} {
		w := callerAPIReq(t, srv, http.MethodPost, "/v1/chat/completions", key, `{"model":"slow","messages":[{"role":"user","content":"hi"}]}`)
		if w.Code != http.StatusOK {
			t.Errorf("a call of %s = %d %s", org, w.Code, w.Body)
		}
	}
	if len(items) > 0 {
		t.Errorf("%d more items run", len(items))
	}
}
