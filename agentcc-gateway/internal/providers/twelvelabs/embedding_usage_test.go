package twelvelabs

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestCreateEmbedding_LeavesUsageNilWhenUpstreamOmitsItAndEstimatorCoversIt(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"model_name":"marengo3.0","text_embedding":{"segments":[{"float":[0.25,0.75]}]}}`))
	}))
	defer srv.Close()

	p := newTestProvider(t, srv.URL)
	req := &models.EmbeddingRequest{
		Model: "marengo3.0",
		Input: json.RawMessage(`["a person riding a bicycle","cat"]`),
	}
	resp, err := p.CreateEmbedding(context.Background(), req)
	if err != nil {
		t.Fatalf("CreateEmbedding error: %v", err)
	}
	if resp.Usage != nil {
		t.Fatalf("expected nil resp.Usage when upstream omits usage, got %+v", resp.Usage)
	}
	est := p.EstimateEmbeddingUsage(req)
	if est == nil {
		t.Fatalf("expected non-nil EstimateEmbeddingUsage")
	}
	// "a person riding a bicycle": max(ceil(25/4)=7, 5*13/10=6) = 7; "cat": max(1, 1) = 1; sum = 8.
	want := 8
	if est.PromptTokens != want || est.TotalTokens != want {
		t.Errorf("estimated usage = %+v, want prompt=%d total=%d", est, want, want)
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

func TestEstimateEmbeddingUsage_FloorAndEdgeCases(t *testing.T) {
	p := &Provider{}
	if got := p.EstimateEmbeddingUsage(nil); got != nil {
		t.Errorf("nil request = %+v, want nil", got)
	}
	if got := p.EstimateEmbeddingUsage(&models.EmbeddingRequest{Input: json.RawMessage(`[]`)}); got != nil {
		t.Errorf("empty array = %+v, want nil", got)
	}
	// Empty and whitespace-only inputs still floor at 1 token each so paid calls never bill 0.
	got := p.EstimateEmbeddingUsage(&models.EmbeddingRequest{
		Input: json.RawMessage(`["","   "]`),
	})
	if got == nil || got.PromptTokens != 2 || got.TotalTokens != 2 {
		t.Errorf("empty/whitespace inputs = %+v, want prompt=2 total=2", got)
	}
}
