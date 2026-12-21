package billing

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestP1_1_EstimateWorstCaseMicrosMultipliesByN(t *testing.T) {
	price := models.PriceCard{
		Prompt:     0.000001, // $1 / 1M input
		Completion: 0.000010, // $10 / 1M output
		Request:    0.001,    // $0.001 per request
	}
	maxTok := 1000
	baseReq := &models.ChatCompletionRequest{
		Model:     "gpt-test",
		MaxTokens: &maxTok,
	}

	estDefault := EstimateWorstCaseMicros(baseReq, price, 0, 4096)

	n1 := 1
	req1 := &models.ChatCompletionRequest{Model: "gpt-test", MaxTokens: &maxTok, N: &n1}
	est1 := EstimateWorstCaseMicros(req1, price, 0, 4096)
	if est1 != estDefault {
		t.Fatalf("n=1 (%d) != nil n (%d)", est1, estDefault)
	}

	// Non-positive N clamps to 1 (never reduces output estimate to 0 or negative).
	for _, badN := range []int{0, -5} {
		n := badN
		reqBad := &models.ChatCompletionRequest{Model: "gpt-test", MaxTokens: &maxTok, N: &n}
		if got := EstimateWorstCaseMicros(reqBad, price, 0, 4096); got != est1 {
			t.Fatalf("n=%d got %d micros, want %d (clamped to 1)", badN, got, est1)
		}
	}

	// n=10 must multiply output cost by 10x (input and flat request fee remain 1x).
	n10 := 10
	req10 := &models.ChatCompletionRequest{Model: "gpt-test", MaxTokens: &maxTok, N: &n10}
	est10 := EstimateWorstCaseMicros(req10, price, 0, 4096)
	// Output per completion = 1000 * $10/1M = $0.01 (10,000 micros).
	// Difference between n=10 and n=1 must be exactly 9 * 10,000 = 90,000 micros.
	if diff := est10 - est1; diff != 90_000 {
		t.Fatalf("P1-1 regression: n=10 vs n=1 delta=%d micros, want 90000 (est1=%d est10=%d)", diff, est1, est10)
	}
}
