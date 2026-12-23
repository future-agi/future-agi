package twelvelabs

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/future-agi/agentcc-gateway/internal/models"
)

func TestCreateEmbedding_EstimatesUsageWhenUpstreamOmitsIt(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"model_name":"marengo3.0","text_embedding":{"segments":[{"float":[0.25,0.75]}]}}`))
	}))
	defer srv.Close()

	p := newTestProvider(t, srv.URL)
	resp, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{
		Model: "marengo3.0",
		Input: json.RawMessage(`["a person riding a bicycle","cat"]`),
	})
	if err != nil {
		t.Fatalf("CreateEmbedding error: %v", err)
	}
	if resp.Usage == nil {
		t.Fatalf("expected non-nil Usage on embedding response")
	}
	// "a person riding a bicycle" = 25 runes -> ceil(25/4) = 7; "cat" = 3 runes -> 1; sum = 8.
	want := 8
	if resp.Usage.PromptTokens != want || resp.Usage.TotalTokens != want {
		t.Errorf("usage = %+v, want prompt=%d total=%d", resp.Usage, want, want)
	}
}

func TestCreateEmbedding_UsesUpstreamReportedUsageWhenPresent(t *testing.T) {
	call := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		call++
		w.Header().Set("Content-Type", "application/json")
		if call == 1 {
			_, _ = w.Write([]byte(`{"model_name":"marengo3.0","text_embedding":{"segments":[{"float":[0.1,0.2]}]},"usage":{"tokens":14}}`))
			return
		}
		_, _ = w.Write([]byte(`{"model_name":"marengo3.0","text_embedding":{"segments":[{"float":[0.3,0.4]}]},"usage":{"input_tokens":9}}`))
	}))
	defer srv.Close()

	p := newTestProvider(t, srv.URL)
	resp, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{
		Model: "marengo3.0",
		Input: json.RawMessage(`["first text","second text"]`),
	})
	if err != nil {
		t.Fatalf("CreateEmbedding error: %v", err)
	}
	if resp.Usage == nil {
		t.Fatalf("expected non-nil Usage on embedding response")
	}
	want := 23
	if resp.Usage.PromptTokens != want || resp.Usage.TotalTokens != want {
		t.Errorf("usage = %+v, want prompt=%d total=%d", resp.Usage, want, want)
	}
}

func TestEstimateEmbeddingTokens(t *testing.T) {
	cases := []struct {
		text string
		want int
	}{
		{"", 0},
		{"   ", 0},
		{"a", 1},
		{"abcd", 1},
		{"abcde", 2},
		{"a person riding a bicycle", 7},
	}
	for _, tc := range cases {
		if got := estimateEmbeddingTokens(tc.text); got != tc.want {
			t.Errorf("estimateEmbeddingTokens(%q) = %d, want %d", tc.text, got, tc.want)
		}
	}
}
