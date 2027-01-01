package server

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

const storedStreamResponse = `{"id":"resp_stream_stored","object":"response","status":"completed","model":"gpt-4o","output":[{"type":"message","id":"msg_stored","status":"completed","role":"assistant","content":[{"type":"output_text","text":"hi","annotations":[]}]}],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2},"metadata":{"fixture":"stream-storage"}}`

// Use the existing authenticated BYOK gateway fixture, with native Responses
// events rather than a chat stream. The terminal response must be stored intact,
// not the chat-shaped response used internally for pricing and output checks.
func newStoredStreamGateway(t *testing.T, event, response string, block bool) *postBlockGateway {
	t.Helper()
	setup := postBlockSetup{upstream: func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/responses" {
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, "event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_stream_stored\",\"status\":\"in_progress\",\"store\":false}}\n\n")
		w.(http.Flusher).Flush()
		if event != "" {
			terminal := fmt.Sprintf("event: %s\ndata: {\"type\":%q,\"response\":%s}\n\n", event, event, response)
			// The retained response must survive reads that split a data line.
			mid := len(terminal) / 2
			fmt.Fprint(w, terminal[:mid])
			w.(http.Flusher).Flush()
			fmt.Fprint(w, terminal[mid:])
			w.(http.Flusher).Flush()
		}
	}}
	if block {
		setup.staticRule = answerBlockRule
	}
	return newPostBlockGateway(t, setup)
}

func TestResponsesStream_StoredResponseLifecycle(t *testing.T) {
	// Whether a streamed response is kept follows the client's request, never
	// the upstream's store echo: some upstreams (OpenRouter) echo store false
	// on every response, so a client that asked to store keeps it.
	echoedStoreFalse := strings.Replace(storedStreamResponse, `"object":"response"`, `"object":"response","store":false`, 1)
	// The client is told that it is kept.
	saysKept := strings.Replace(echoedStoreFalse, `"store":false`, `"store":true`, 1)
	for _, tc := range []struct {
		name, store, response, want string
	}{
		{"default storage", "", storedStreamResponse, storedStreamResponse},
		{"explicit storage", `,"store":true`, storedStreamResponse, storedStreamResponse},
		{"explicit storage, upstream echoes store false", `,"store":true`, echoedStoreFalse, saysKept},
		{"default storage, upstream echoes store false", "", echoedStoreFalse, saysKept},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newStoredStreamGateway(t, "response.completed", tc.response, false)
			body := `{"model":"gpt-4o","input":"hi","stream":true` + tc.store + `}`
			created := objCall(t, g.srv, http.MethodPost, "/v1/responses", postBlockKey, body,
				map[string]string{"x-api-key": postBlockOpsKey})
			if created.Code != http.StatusOK || !strings.Contains(created.Body.String(), `"type":"response.completed","response":`+tc.want) {
				t.Fatalf("stream did not complete with %s: %d %s", tc.want, created.Code, created.Body.String())
			}
			path := "/v1/responses/resp_stream_stored"
			for _, method := range []string{http.MethodGet, http.MethodDelete} {
				other := objCall(t, g.srv, method, path, postBlockOpsKey, "", nil)
				if other.Code != http.StatusNotFound {
					t.Errorf("%s by another tenant: got %d, want 404", method, other.Code)
				}
			}
			got := objCall(t, g.srv, http.MethodGet, path, postBlockKey, "", nil)
			if got.Code != http.StatusOK || got.Body.String() != tc.want {
				t.Fatalf("GET completed response: %d %s; want the complete native response object", got.Code, got.Body.String())
			}
			store := g.srv.handlers.responsesStore
			stored := store.Get("resp_stream_stored", postBlockOrg)
			if stored == nil || stored.ContinuationBinding == "" || !store.CanContinue(stored.ID, postBlockOrg, stored.ContinuationBinding) ||
				store.CanContinue(stored.ID, "", stored.ContinuationBinding) || store.CanContinue(stored.ID, postBlockOrg, "different-binding") {
				t.Fatal("stream storage lost the exact tenant and continuation binding")
			}
			deleted := objCall(t, g.srv, http.MethodDelete, path, postBlockKey, "", nil)
			if deleted.Code != http.StatusOK || mediaDecode(t, deleted)["deleted"] != true {
				t.Fatalf("DELETE completed response: %d %s", deleted.Code, deleted.Body.String())
			}
			if store.CanContinue(stored.ID, postBlockOrg, stored.ContinuationBinding) {
				t.Error("deleted streamed response still authorizes continuation")
			}
			for _, method := range []string{http.MethodGet, http.MethodDelete} {
				got := objCall(t, g.srv, method, path, postBlockKey, "", nil)
				if got.Code != http.StatusNotFound {
					t.Errorf("%s after deletion: got %d, want 404", method, got.Code)
				}
			}
		})
	}
}

// leavingClient is a client that goes away when the last event of its stream is
// written: it has read that event, or the write fails.
type leavingClient struct {
	*httptest.ResponseRecorder
	leave     context.CancelFunc
	readsLast bool
}

func (c *leavingClient) Write(p []byte) (int, error) {
	if !strings.Contains(string(p), "response.completed") {
		return c.ResponseRecorder.Write(p)
	}
	c.leave()
	if !c.readsLast {
		return 0, errors.New("the client is gone")
	}
	return c.ResponseRecorder.Write(p)
}

func streamFor(ctx context.Context, g *postBlockGateway, client http.ResponseWriter) {
	req := httptest.NewRequestWithContext(ctx, http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"gpt-4o","input":"hi","stream":true}`))
	req.Header.Set("Authorization", "Bearer "+postBlockKey)
	req.Header.Set("Content-Type", "application/json")
	g.srv.httpServer.Handler.ServeHTTP(client, req)
}

// A client can leave once it has seen the last event, and the connection can
// break right before. The answer is whole by then, and GET must have it.
func TestResponsesStream_StoresTheWholeAnswerOfAClientThatLeft(t *testing.T) {
	for name, readsLast := range map[string]bool{"after the last event": true, "before the last event": false} {
		t.Run(name, func(t *testing.T) {
			g := newStoredStreamGateway(t, "response.completed", storedStreamResponse, false)
			ctx, leave := context.WithCancel(context.Background())
			defer leave()
			streamFor(ctx, g, &leavingClient{ResponseRecorder: httptest.NewRecorder(), leave: leave, readsLast: readsLast})
			got := objCall(t, g.srv, http.MethodGet, "/v1/responses/resp_stream_stored", postBlockKey, "", nil)
			if got.Code != http.StatusOK || got.Body.String() != storedStreamResponse {
				t.Errorf("GET = %d %s, want the whole response", got.Code, got.Body.String())
			}
		})
	}
}

// The checks on the answer still run when the client has left, and one that they
// refuse is not stored.
func TestResponsesStream_DoesNotStoreARefusedAnswerOfAClientThatLeft(t *testing.T) {
	ctx, leave := context.WithCancel(context.Background())
	defer leave()
	g := newPostBlockGateway(t, postBlockSetup{staticRule: answerBlockRule, upstream: func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/responses" {
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprintf(w, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":%s}\n\n", storedStreamResponse)
		w.(http.Flusher).Flush()
		time.Sleep(50 * time.Millisecond) // the gateway reads it and waits for more
		leave()
		<-r.Context().Done()
	}})
	streamFor(ctx, g, httptest.NewRecorder())
	if got := objCall(t, g.srv, http.MethodGet, "/v1/responses/resp_stream_stored", postBlockKey, "", nil); got.Code != http.StatusNotFound {
		t.Errorf("GET of a refused answer = %d %s, want 404", got.Code, got.Body.String())
	}
}

func TestResponsesStream_DoesNotStoreUnretainedAnswers(t *testing.T) {
	for _, tc := range []struct {
		name, requestStore, event, response string
		block                               bool
	}{
		{"request opts out even without echoed store", `,"store":false`, "response.completed", storedStreamResponse, false},
		{"no terminal event", "", "", "", false},
		{"failed response", "", "response.failed", strings.Replace(storedStreamResponse, `"status":"completed"`, `"status":"failed"`, 1), false},
		{"incomplete response", "", "response.incomplete", strings.Replace(storedStreamResponse, `"status":"completed"`, `"status":"incomplete","store":false`, 1), false},
		{"missing response", "", "response.completed", "null", false},
		{"malformed response", "", "response.completed", "{", false},
		{"output blocked", "", "response.completed", storedStreamResponse, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newStoredStreamGateway(t, tc.event, tc.response, tc.block)
			body := `{"model":"gpt-4o","input":"hi","stream":true` + tc.requestStore + `}`
			created := objCall(t, g.srv, http.MethodPost, "/v1/responses", postBlockKey, body, nil)
			if created.Code != http.StatusOK {
				t.Fatalf("create stream: %d %s", created.Code, created.Body.String())
			}
			if tc.block && (!strings.Contains(created.Body.String(), "content_blocked") || strings.Contains(created.Body.String(), "response.completed")) {
				t.Fatalf("output policy did not withhold the completed response: %s", created.Body.String())
			}
			// The first event says what the client asked for (a blocked answer has
			// none). The last one never says that a response which is not kept is
			// stored.
			first, last, _ := strings.Cut(created.Body.String(), "\n\n")
			if asked := tc.requestStore == "" && !tc.block; strings.Contains(first, `"store":true`) != asked || strings.Contains(last, `"store":true`) {
				t.Errorf("store in the first event should be %t, and never true in the last: %s", asked, created.Body.String())
			}
			path := "/v1/responses/resp_stream_stored"
			if got := objCall(t, g.srv, http.MethodGet, path, postBlockKey, "", nil); got.Code != http.StatusNotFound {
				t.Errorf("GET unretained response: %d %s, want 404", got.Code, got.Body.String())
			}
			// L01 records the created ID's continuation authority without a body.
			// Preserve its deletion semantics: DELETE revokes that authority even
			// when GET has no answer. Request store:false records nothing at all.
			wantDelete := http.StatusOK
			if tc.requestStore == `,"store":false` {
				wantDelete = http.StatusNotFound
			}
			if got := objCall(t, g.srv, http.MethodDelete, path, postBlockKey, "", nil); got.Code != wantDelete {
				t.Errorf("DELETE lifecycle record: %d %s, want %d", got.Code, got.Body.String(), wantDelete)
			}
			if got := objCall(t, g.srv, http.MethodPost, "/v1/responses", postBlockKey, continuationBody("resp_stream_stored", true), nil); got.Code != http.StatusNotFound {
				t.Errorf("continuation after deletion: %d %s, want 404", got.Code, got.Body.String())
			}
		})
	}
}

func TestResponsesStream_DoesNotStoreAfterSkippedTerminalEvent(t *testing.T) {
	g := newPostBlockGateway(t, postBlockSetup{upstream: func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/responses" {
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprintf(w, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":%s}\n\n", storedStreamResponse)
		w.(http.Flusher).Flush()
		// A skipped final event must not publish an earlier, stale answer.
		fmt.Fprintf(w, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_stream_stored\",\"padding\":%q}}\n\n", strings.Repeat("x", maxResponsesUsageLineBytes))
	}})
	created := objCall(t, g.srv, http.MethodPost, "/v1/responses", postBlockKey, `{"model":"gpt-4o","input":"hi","stream":true}`, nil)
	if created.Code != http.StatusOK {
		t.Fatalf("create stream: %d", created.Code)
	}
	if got := objCall(t, g.srv, http.MethodGet, "/v1/responses/resp_stream_stored", postBlockKey, "", nil); got.Code != http.StatusNotFound {
		t.Errorf("GET after skipped terminal event: %d %s, want 404", got.Code, got.Body.String())
	}
}

// The created/in-progress event records ownership of the response ID as the
// client asked, even when the upstream echoes store false on it. With no
// terminal event there is no readable body, but DELETE still finds the record.
func TestResponsesStream_CreatedEventStoreFalseEchoKeepsOwnership(t *testing.T) {
	for _, tc := range []struct{ name, store string }{
		{"default storage", ""},
		{"explicit storage", `,"store":true`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newPostBlockGateway(t, postBlockSetup{upstream: func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/v1/responses" {
					return
				}
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprint(w, "event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_stream_stored\",\"status\":\"in_progress\",\"store\":false}}\n\n")
				w.(http.Flusher).Flush()
			}})
			body := `{"model":"gpt-4o","input":"hi","stream":true` + tc.store + `}`
			if created := objCall(t, g.srv, http.MethodPost, "/v1/responses", postBlockKey, body, nil); created.Code != http.StatusOK {
				t.Fatalf("create stream: %d %s", created.Code, created.Body.String())
			}
			path := "/v1/responses/resp_stream_stored"
			if got := objCall(t, g.srv, http.MethodGet, path, postBlockKey, "", nil); got.Code != http.StatusNotFound {
				t.Errorf("GET without a terminal response: %d %s, want 404", got.Code, got.Body.String())
			}
			if got := objCall(t, g.srv, http.MethodDelete, path, postBlockKey, "", nil); got.Code != http.StatusOK {
				t.Errorf("DELETE ownership record: %d %s, want 200; the upstream's store false echo dropped it", got.Code, got.Body.String())
			}
		})
	}
}
