package external

import (
	"context"
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestEnkrypt_BoundsDetailMessageAndScores(t *testing.T) {
	huge := "unsafe detail:\nline2\t" + strings.Repeat("x", 2048)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]interface{}{
			"summary": map[string]interface{}{
				"toxicity": float64(5),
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
	if result.Score < 0 || result.Score > 1.0 {
		t.Fatalf("score = %v, want within [0, 1]", result.Score)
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

func TestExternal_RejectsOutOfRangeThresholds(t *testing.T) {
	cases := []struct {
		name string
		key  string
		val  interface{}
	}{
		{"negative confidence_threshold", "confidence_threshold", -0.1},
		{"gt1 confidence_threshold", "confidence_threshold", 1.2},
		{"nan confidence_threshold", "confidence_threshold", math.NaN()},
		{"inf confidence_threshold", "confidence_threshold", math.Inf(1)},
		{"non-numeric confidence_threshold", "confidence_threshold", "0.5"},
		{"negative score_threshold", "score_threshold", -0.01},
		{"gt1 score_threshold", "score_threshold", 1.5},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			g := newGuard("ext-threshold", map[string]interface{}{
				"provider": "enkrypt",
				"api_key":  "ek-test",
				tc.key:     tc.val,
			})
			res := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hello")}))
			if res.Pass {
				t.Fatalf("invalid %s=%v must fail closed", tc.key, tc.val)
			}
			if !strings.Contains(res.Message, tc.key) {
				t.Errorf("message = %q, want mention of %s", res.Message, tc.key)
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
