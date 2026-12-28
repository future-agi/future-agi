package openai

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A chat call that goes over the Responses API carries the service tier of the answer,
// and a stream the last one that it named.
func TestChatOverResponsesCarriesTheServiceTier(t *testing.T) {
	answer := func(tier string) *responsesResponse {
		var r responsesResponse
		if err := json.Unmarshal([]byte(`{"id":"resp_1","object":"response","model":"gpt-5.6-sol","status":"completed","service_tier":"`+tier+`","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"hi"}]}],"usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15}}`), &r); err != nil {
			t.Fatal(err)
		}
		return &r
	}
	chat, err := answer("flex").toChat()
	if err != nil {
		t.Fatal(err)
	}
	if chat.Usage.ServiceTier != "flex" {
		t.Errorf("the answer has the tier %q, want flex", chat.Usage.ServiceTier)
	}

	var conv responsesStreamConverter
	var tiers []string
	var usage *models.Usage
	for _, ev := range []*responsesStreamEvent{
		{Type: "response.created", Response: answer("priority")},
		{Type: "response.completed", Response: answer("default")},
	} {
		chunks, apiErr := conv.convert(ev)
		if apiErr != nil {
			t.Fatal(apiErr)
		}
		for i := range chunks {
			if tier := chunks[i].AnsweredTier(); tier != "" {
				tiers = append(tiers, tier)
			}
			if chunks[i].Usage != nil {
				usage = chunks[i].Usage
			}
		}
	}
	if len(tiers) < 2 || tiers[0] != "priority" || tiers[len(tiers)-1] != "default" || usage == nil || usage.ServiceTier != "default" {
		t.Errorf("the stream named %v with usage %+v, want priority and then default", tiers, usage)
	}
}

// An error answer that states usage keeps the service tier that it names.
func TestAnErrorWithUsageCarriesTheServiceTier(t *testing.T) {
	err := parseProviderError(500, []byte(`{"error":{"message":"failed"},"service_tier":"flex","usage":{"prompt_tokens":10,"completion_tokens":5}}`))
	if err == nil || err.BillingEvidence == nil || err.BillingEvidence.Usage == nil || err.BillingEvidence.Usage.ServiceTier != "flex" {
		t.Errorf("the error carries %+v, want usage at flex", err)
	}
}
