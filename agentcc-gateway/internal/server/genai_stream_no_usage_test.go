package server

import (
	"context"
	"encoding/json"
	"strconv"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
)

func TestGenAINativeStreamWithoutUsageMetadataEstimatesCost(t *testing.T) {
	var scanner genaifmt.StreamUsageScanner
	chunk := `{"candidates":[{"content":{"role":"model","parts":[{"text":"Hello world from Gemini stream without usage metadata."}]},"finishReason":"STOP"}]}`
	scanner.Write([]byte("data: " + chunk + "\n\n"))

	chars, _ := genaiEventOutputChars([]byte(chunk))
	if chars == 0 {
		t.Fatal("genaiEventOutputChars returned 0 for text chunk")
	}

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "gemini-2.5-flash"
	rc.Provider = "google"
	rc.Request = &models.ChatCompletionRequest{
		Model:    "gemini-2.5-flash",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Say hello"`)}},
	}

	applyGenAIStreamUsageWithEstimate(rc, &scanner, chars)

	if rc.Response == nil || rc.Response.Usage == nil {
		t.Fatal("expected estimated usage on rc.Response when usageMetadata is absent")
	}
	if !rc.Response.Usage.Estimated || rc.Metadata["usage_estimated"] != "true" {
		t.Fatalf("expected estimated flag and metadata, got estimated=%v meta=%q", rc.Response.Usage.Estimated, rc.Metadata["usage_estimated"])
	}
	if rc.Response.Usage.PromptTokens <= 0 || rc.Response.Usage.CompletionTokens <= 0 {
		t.Fatalf("expected positive estimated tokens, got %+v", rc.Response.Usage)
	}

	cp := costplugin.New(true, testModelDBPtr().Load, nil, nil)
	cp.ProcessResponse(context.Background(), rc)
	cost, err := strconv.ParseFloat(rc.Metadata["cost"], 64)
	if err != nil || cost <= 0 {
		t.Fatalf("expected positive cost from estimated usage, got %q (err=%v)", rc.Metadata["cost"], err)
	}

	// Stream with no output and no usageMetadata still leaves rc.Response nil.
	rcEmpty := models.AcquireRequestContext()
	defer rcEmpty.Release()
	rcEmpty.Model = "gemini-2.5-flash"
	var emptyScanner genaifmt.StreamUsageScanner
	applyGenAIStreamUsageWithEstimate(rcEmpty, &emptyScanner, 0)
	if rcEmpty.Response != nil {
		t.Fatalf("expected nil response when neither usage nor output was seen, got %+v", rcEmpty.Response)
	}
}

func TestAnthropicNativeStreamWithoutUsageEstimatesOutput(t *testing.T) {
	var scanner anthropicfmt.StreamUsageScanner
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "claude-sonnet-4-20250514"

	applyAnthropicStreamUsage(rc, &scanner, 40)

	if rc.Response == nil || rc.Response.Usage == nil {
		t.Fatal("expected estimated usage on Anthropic stream without usage events")
	}
	if !rc.Response.Usage.Estimated || rc.Metadata["usage_estimated"] != "true" {
		t.Fatalf("expected estimated flag and metadata, got estimated=%v meta=%q", rc.Response.Usage.Estimated, rc.Metadata["usage_estimated"])
	}
	if rc.Response.Usage.CompletionTokens != 10 {
		t.Fatalf("CompletionTokens = %d, want 10", rc.Response.Usage.CompletionTokens)
	}
}
