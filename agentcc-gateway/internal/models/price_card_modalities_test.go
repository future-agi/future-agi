package models

import (
	"encoding/json"
	"math"
	"testing"
)

func TestPriceCardBillableForEndpoint(t *testing.T) {
	perImage := PriceCard{Image: 0.04}
	perImageToken := PriceCard{Prompt: 2e-6, Completion: 1e-5, Image: 2e-6, ImagePerToken: true}
	tokenOnly := PriceCard{Prompt: 5e-6, Completion: 3e-5}
	inputOnly := PriceCard{Prompt: 2e-8}
	requestOnly := PriceCard{Request: 0.002}
	audioOnly := PriceCard{Audio: 0.0001}
	zeroUnfree := PriceCard{}
	explicitFree := PriceCard{ExplicitFree: true}
	nanImage := PriceCard{Image: math.NaN()}

	// Chat must stay strictly closed for Image != 0 and Audio-only cards.
	if perImage.Billable() || perImage.BillableForEndpoint("chat") {
		t.Error("per-image card must not be billable for chat")
	}
	if perImageToken.Billable() || perImageToken.BillableForEndpoint("image") {
		t.Error("ImagePerToken card must fail closed on chat and image endpoints")
	}
	if audioOnly.Billable() || audioOnly.BillableForEndpoint("chat") {
		t.Error("audio-only card must not be billable for chat")
	}
	if nanImage.ImageBillable() || nanImage.BillableForEndpoint("image") {
		t.Error("NaN image price must not be billable")
	}

	// Non-chat endpoint billability matrix.
	cases := []struct {
		name     string
		card     PriceCard
		endpoint string
		want     bool
	}{
		{"image per-image", perImage, "image", true},
		{"image token-priced", tokenOnly, "image", true},
		{"image request-only", requestOnly, "image", true},
		{"image zero unfree", zeroUnfree, "image", false},
		{"embedding input-only", inputOnly, "embedding", true},
		{"embedding request-only", requestOnly, "embedding", true},
		{"embedding zero unfree", zeroUnfree, "embedding", false},
		{"speech input-only per-char", inputOnly, "speech", true},
		{"speech token-pair rejected", tokenOnly, "speech", false},
		{"speech request-only", requestOnly, "speech_stream", true},
		{"transcription audio-only", audioOnly, "transcription", true},
		{"transcription token-pair", tokenOnly, "transcription", true},
		{"transcription input-only rejected", inputOnly, "transcription", false},
		{"transcription request-only", requestOnly, "translation", true},
		{"rerank input-only", inputOnly, "rerank", true},
		{"rerank request-only", requestOnly, "rerank", true},
		{"rerank token-pair rejected", tokenOnly, "rerank", false},
		{"responses token-pair", tokenOnly, "responses", true},
		{"responses explicit-free", explicitFree, "responses", true},
	}
	for _, tc := range cases {
		if got := tc.card.BillableForEndpoint(tc.endpoint); got != tc.want {
			t.Errorf("%s (%s): got %t, want %t", tc.name, tc.endpoint, got, tc.want)
		}
	}
}

func TestNonChatUsagePreservesReportedCostAndTokens(t *testing.T) {
	var emb EmbeddingUsage
	if err := json.Unmarshal([]byte(`{"prompt_tokens":42,"total_tokens":42,"cost":0.0012}`), &emb); err != nil {
		t.Fatal(err)
	}
	if emb.PromptTokens != 42 || string(emb.ReportedCostExtra()["cost"]) != "0.0012" {
		t.Fatalf("emb = %+v", emb)
	}

	tr, err := NewTranscriptionResponse([]byte(`{"text":"hello","usage":{"input_tokens":100,"output_tokens":20,"seconds":4.5,"cost":0.003}}`), "application/json")
	if err != nil {
		t.Fatal(err)
	}
	if tr.AudioSeconds != 4.5 || tr.Usage == nil || tr.Usage.PromptTokens != 100 || tr.Usage.CompletionTokens != 20 || tr.Usage.Cost == nil || *tr.Usage.Cost != 0.003 {
		t.Fatalf("tr = %+v usage=%+v", tr, tr.Usage)
	}

	var rr RerankResponse
	if err := json.Unmarshal([]byte(`{"id":"r1","results":[],"usage":{"prompt_tokens":250,"cost":0.0005}}`), &rr); err != nil {
		t.Fatal(err)
	}
	if rr.InputTokens() != 250 || rr.Usage == nil || rr.Usage.Cost == nil || *rr.Usage.Cost != 0.0005 {
		t.Fatalf("rr = %+v usage=%+v", rr, rr.Usage)
	}
}
