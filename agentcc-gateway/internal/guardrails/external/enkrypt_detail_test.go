package external

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestEnkrypt_BoundsDetailMessageAndScores(t *testing.T) {
	huge := "unsafe detail:\nline2\t" + strings.Repeat("x", 2048)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]interface{}{
			"summary": map[string]interface{}{
				"toxicity": 0.75,
			},
			"details": map[string]interface{}{
				"toxicity": map[string]interface{}{
					"toxicity":  0.85,
					"raw_count": 42.0,
				},
			},
			"result_message": huge,
		})
	}))
	defer srv.Close()

	g := newGuard("test-enkrypt-bound", map[string]interface{}{
		"provider": "enkrypt",
		"api_key":  "ek-test",
		"endpoint": srv.URL,
	})

	result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "toxic")}))
	if result.Pass {
		t.Fatal("expected enkrypt to fail")
	}
	if result.Err != nil {
		t.Fatalf("unexpected execution error: %v", result.Err)
	}
	if result.Score != 0.85 {
		t.Fatalf("score = %v, want 0.85 (raw_count=42.0 must be ignored)", result.Score)
	}
	if len(result.Message) > maxExternalDetailBytes {
		t.Fatalf("message length = %d, want <= %d", len(result.Message), maxExternalDetailBytes)
	}
	if strings.ContainsAny(result.Message, "\r\n\t") {
		t.Errorf("message retained control characters: %q", result.Message)
	}
	if !strings.HasSuffix(result.Message, "...") {
		t.Errorf("oversized message should end with ellipsis, got %q", result.Message)
	}
}

// A threshold inside the config of an outside check never keeps the check from
// running, as in v1.68. presidio reads a score_threshold that is text as the
// default 0.5, and reports nothing above 1. The other providers do not read the
// fields, so the service's own verdict counts.
func TestExternalChecksRunWithAnyThresholdInTheirConfig(t *testing.T) {
	var calls atomic.Int32
	reply := ""
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(reply))
	}))
	defer srv.Close()

	replies := map[string]struct{ clean, found string }{
		"presidio": {`[]`, `[{"entity_type":"PERSON","score":0.9,"start":0,"end":4}]`},
		"lakera":   {`{"flagged":false}`, `{"flagged":true}`},
	}
	for _, tc := range []struct {
		provider, key string
		val           interface{}
		finds         bool
	}{
		{"presidio", "score_threshold", 0.5, true},
		{"presidio", "score_threshold", "0.5", true},
		{"presidio", "score_threshold", "", true},
		{"presidio", "score_threshold", 70.0, false},
		{"presidio", "score_threshold", 70, false},
		{"presidio", "confidence_threshold", "0.8", true},
		{"presidio", "confidence_threshold", 80.0, true},
		{"lakera", "score_threshold", 70.0, true},
		{"lakera", "score_threshold", "0.5", true},
		{"lakera", "confidence_threshold", 80.0, true},
		{"lakera", "confidence_threshold", "0.8", true},
	} {
		t.Run(fmt.Sprintf("%s/%s=%v", tc.provider, tc.key, tc.val), func(t *testing.T) {
			g := newGuard("ext-threshold", map[string]interface{}{
				"provider": tc.provider, "endpoint": srv.URL, "api_key": "test", tc.key: tc.val,
			})
			for _, found := range []bool{false, true} {
				reply = replies[tc.provider].clean
				if found {
					reply = replies[tc.provider].found
				}
				before := calls.Load()
				res := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "John")}))
				if calls.Load() != before+1 {
					t.Fatalf("the service was called %d times, want once: %+v", calls.Load()-before, res)
				}
				if want := !found || !tc.finds; res.Err != nil || res.Pass != want {
					t.Errorf("found %v: pass %v (%s, %v), want %v", found, res.Pass, res.Message, res.Err, want)
				}
			}
		})
	}
}

func TestBoundExternalDetail_UTF8Safe(t *testing.T) {
	s := strings.Repeat("é", 400)
	got := boundExternalDetail(s, 64)
	if len(got) > 64 {
		t.Fatalf("len(got) = %d, want <= 64", len(got))
	}
	if !strings.HasSuffix(got, "...") {
		t.Fatalf("got %q, want ellipsis suffix", got)
	}
}
