package routing

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A failed mirror call keeps its error text as ShadowResult.ShadowError, and
// the ShadowFlusher POSTs it to the control plane's webhook. An upstream error
// that quotes the URL it called carries whatever credential that URL held, so
// the body the control plane receives must not contain it, while the rest of
// the diagnostic and every other field arrive as they would without one.

// reShadowCase is one upstream error text: wantSame marks the control, whose
// text must arrive byte-for-byte.
type reShadowCase struct {
	name     string
	errText  string
	wantSame bool
}

// reShadowCases mirrors internal/models/redact_test.go: one URL form per case,
// all synthetic (SYNTH... on provider.invalid).
func reShadowCases() []reShadowCase {
	wrap := func(u string) string {
		return "upstream rejected the call to " + u + ": permission denied"
	}
	return []reShadowCase{
		{name: "key_in_query", errText: wrap("https://provider.invalid/v1beta/models/m:streamGenerateContent?alt=sse&key=SYNTHKEYvalue0001")},
		{name: "sig_in_query", errText: wrap("https://provider.invalid/blob/c?sv=2024-11-04&sig=SYNTHSIGvalue0002")},
		{name: "api_key_in_query", errText: wrap("https://provider.invalid/v1/chat?api_key=SYNTHAPIKEYvalue0003")},
		{name: "access_token_in_query", errText: wrap("https://provider.invalid/v1/files?access_token=SYNTHACCESSvalue0004")},
		{name: "user_and_password_in_host", errText: wrap("https://svc-account:SYNTHPASSvalue0005@provider.invalid/v1/messages")},
		{name: "user_only_in_host", errText: wrap("https://SYNTHUSERTOKENvalue0006@provider.invalid/v1/messages")},
		{name: "bad_percent_escape", errText: wrap("https://provider.invalid/v1/x?key=SYNTHBADESCvalue0007&q=%zz")},
		{name: "control_no_credential", errText: "upstream overloaded, retry later (https://provider.invalid/v1/messages)", wantSame: true},
	}
}

// reShadowWebhook is an httptest control-plane webhook that records every POST.
type reShadowWebhook struct {
	srv    *httptest.Server
	mu     sync.Mutex
	bodies [][]byte
	ctypes []string
	method []string
}

func reShadowNewWebhook(t *testing.T) *reShadowWebhook {
	t.Helper()
	w := &reShadowWebhook{}
	w.srv = httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		w.mu.Lock()
		w.bodies = append(w.bodies, b)
		w.ctypes = append(w.ctypes, r.Header.Get("Content-Type"))
		w.method = append(w.method, r.Method)
		w.mu.Unlock()
		rw.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(w.srv.Close)
	return w
}

// reShadowFlushOnce runs a real ShadowFlusher over store against the webhook
// and returns the single POST body it sent.
func reShadowFlushOnce(t *testing.T, store *ShadowStore) []byte {
	t.Helper()
	w := reShadowNewWebhook(t)
	f := NewShadowFlusher(store, w.srv.URL, "", time.Hour)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	f.Close(ctx)

	w.mu.Lock()
	defer w.mu.Unlock()
	if len(w.bodies) != 1 {
		t.Fatalf("webhook got %d POSTs, want 1", len(w.bodies))
	}
	if w.method[0] != http.MethodPost {
		t.Errorf("webhook method = %q, want POST", w.method[0])
	}
	if w.ctypes[0] != "application/json" {
		t.Errorf("webhook Content-Type = %q, want application/json", w.ctypes[0])
	}
	return w.bodies[0]
}

// reShadowDecodeOne decodes a flush body that must hold exactly one result
// under "results" and nothing else.
func reShadowDecodeOne(t *testing.T, body []byte) map[string]any {
	t.Helper()
	var envelope map[string]json.RawMessage
	if err := json.Unmarshal(body, &envelope); err != nil {
		t.Fatalf("flush body is not JSON: %v\n%s", err, body)
	}
	if len(envelope) != 1 || envelope["results"] == nil {
		t.Fatalf("flush body envelope keys = %v, want only results\n%s", reShadowKeys(envelope), body)
	}
	var results []map[string]any
	if err := json.Unmarshal(envelope["results"], &results); err != nil {
		t.Fatalf("results is not an array of objects: %v\n%s", err, body)
	}
	if len(results) != 1 {
		t.Fatalf("results has %d entries, want 1\n%s", len(results), body)
	}
	return results[0]
}

func reShadowKeys(m map[string]json.RawMessage) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	return out
}

// reShadowCheckError asserts the received shadow_error for tc.
func reShadowCheckError(t *testing.T, body []byte, got any, tc reShadowCase, wantFull string) {
	t.Helper()
	gotText, ok := got.(string)
	if !ok {
		t.Fatalf("shadow_error = %#v, want a string\nbody: %s", got, body)
	}
	if tc.wantSame {
		if gotText != wantFull {
			t.Errorf("credential-free shadow_error was rewritten:\n  sent:     %s\n  received: %s", wantFull, gotText)
		}
		return
	}
	if strings.Contains(string(body), "SYNTH") {
		t.Errorf("the control plane received the credential in the flush body:\n%s", body)
	}
	for _, keep := range []string{"permission denied", "provider.invalid", "upstream rejected the call to"} {
		if !strings.Contains(gotText, keep) {
			t.Errorf("shadow_error lost %q, which is diagnostic, not secret:\n%s", keep, gotText)
		}
	}
}

func TestRedactEdgesShadowFlushPostBody(t *testing.T) {
	// Flush table: a ShadowResult as the mirror stores it for a failed call,
	// put in a real ShadowStore and sent by a real ShadowFlusher.
	created := time.Date(2026, 11, 25, 10, 30, 0, 0, time.UTC)
	base := ShadowResult{
		RequestID:       "req-reshadow-1",
		ExperimentID:    "exp-reshadow",
		SourceModel:     "gpt-4o",
		ShadowModel:     "target-model",
		SourceResponse:  "the production answer",
		ShadowResponse:  "",
		SourceLatencyMs: 321,
		ShadowLatencyMs: 87,
		SourceTokens:    42,
		ShadowTokens:    0,
		SourceStatus:    200,
		ShadowStatus:    0,
		PromptHash:      "abc123",
		CreatedAt:       created,
	}

	for _, tc := range reShadowCases() {
		t.Run("flush/"+tc.name, func(t *testing.T) {
			r := base
			r.ShadowError = tc.errText
			store := NewShadowStore(10)
			store.Add(r)

			body := reShadowFlushOnce(t, store)
			got := reShadowDecodeOne(t, body)

			if tc.wantSame {
				want, err := json.Marshal(shadowFlushPayload{Results: []ShadowResult{r}})
				if err != nil {
					t.Fatal(err)
				}
				if string(body) != string(want) {
					t.Errorf("credential-free flush body changed:\n  want: %s\n  got:  %s", want, body)
				}
			}
			reShadowCheckError(t, body, got["shadow_error"], tc, tc.errText)

			// Every other field arrives exactly as it does without a credential.
			wantBody, err := json.Marshal(shadowFlushPayload{Results: []ShadowResult{base}})
			if err != nil {
				t.Fatal(err)
			}
			want := reShadowDecodeOne(t, wantBody)
			delete(got, "shadow_error")
			if !reflect.DeepEqual(got, want) {
				t.Errorf("non-error fields changed:\n  want: %v\n  got:  %v", want, got)
			}
		})
	}

	// Mirror path: a real Mirror whose target provider fails with an error
	// quoting the URL; the real goroutine stores the ShadowResult and a real
	// ShadowFlusher sends it. The error is a plain Go error, not one built by
	// a models.Err* constructor (those already redact their message): a
	// MirrorProvider may return any error, and the sink stores err.Error().
	for _, tc := range reShadowCases() {
		t.Run("mirror/"+tc.name, func(t *testing.T) {
			upstreamErr := errors.New(tc.errText)
			target := &mockMirrorProvider{fn: func(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
				return nil, upstreamErr
			}}
			m := NewMirror(config.MirrorConfig{
				Enabled: true,
				Rules: []config.MirrorRule{{
					SourceModel: "gpt-4o", TargetProvider: "target", TargetModel: "target-model",
					SampleRate: 1.0, ExperimentID: "exp-reshadow",
				}},
			}, func(id string) (MirrorProvider, bool) { return target, id == "target" })
			store := NewShadowStore(10)
			m.Store = store

			req := &models.ChatCompletionRequest{
				Model:    "gpt-4o",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
			}
			m.ExecuteAsync(req, "openai", "gpt-4o", &ProductionInfo{
				RequestID: "req-reshadow-mirror", Model: "gpt-4o", Response: "the production answer",
				LatencyMs: 321, Tokens: 42, StatusCode: 200,
			})
			deadline := time.Now().Add(5 * time.Second)
			for store.Len() == 0 && time.Now().Before(deadline) {
				time.Sleep(5 * time.Millisecond)
			}
			if store.Len() != 1 {
				t.Fatalf("mirror stored %d results, want 1", store.Len())
			}

			body := reShadowFlushOnce(t, store)
			got := reShadowDecodeOne(t, body)
			reShadowCheckError(t, body, got["shadow_error"], tc, upstreamErr.Error())

			wantFields := map[string]any{
				"request_id":         "req-reshadow-mirror",
				"experiment_id":      "exp-reshadow",
				"source_model":       "gpt-4o",
				"shadow_model":       "target-model",
				"source_response":    "the production answer",
				"shadow_response":    "",
				"source_latency_ms":  float64(321),
				"source_tokens":      float64(42),
				"shadow_tokens":      float64(0),
				"source_status_code": float64(200),
				"shadow_status_code": float64(0),
				"prompt_hash":        hashPrompt(req),
			}
			for k, v := range wantFields {
				if !reflect.DeepEqual(got[k], v) {
					t.Errorf("%s = %#v, want %#v", k, got[k], v)
				}
			}
			if lat, ok := got["shadow_latency_ms"].(float64); !ok || lat < 0 {
				t.Errorf("shadow_latency_ms = %#v, want a non-negative number", got["shadow_latency_ms"])
			}
			if _, ok := got["created_at"].(string); !ok {
				t.Errorf("created_at = %#v, want a timestamp string", got["created_at"])
			}
		})
	}
}
