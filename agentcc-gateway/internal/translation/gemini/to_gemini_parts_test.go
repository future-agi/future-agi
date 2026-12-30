package gemini_test

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestResponseFromCanonical_ArrayContentRefusalAndThinkingPreserved(t *testing.T) {
	t.Run("multipart array with thinking text and inline image", func(t *testing.T) {
		compDetails := json.RawMessage(`{"reasoning_tokens":7}`)
		resp := &models.ChatCompletionResponse{
			ID:    "resp-1",
			Model: "mistral-large-4-0",
			Choices: []models.Choice{{
				Index: 0,
				Message: models.Message{
					Role: "assistant",
					Content: json.RawMessage(`[
						{"type":"thinking","thinking":[{"type":"text","text":"Thinking step."}]},
						{"type":"text","text":"Visible answer."},
						{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo="}}
					]`),
				},
				FinishReason: "stop",
			}},
			Usage: &models.Usage{
				PromptTokens:            10,
				CompletionTokens:        20,
				TotalTokens:             30,
				CompletionTokensDetails: &compDetails,
			},
		}

		b, err := translator().ResponseFromCanonical(resp)
		if err != nil {
			t.Fatalf("ResponseFromCanonical: %v", err)
		}

		var got struct {
			Candidates []struct {
				Content struct {
					Parts []struct {
						Thought    bool   `json:"thought"`
						Text       string `json:"text"`
						InlineData *struct {
							MimeType string `json:"mimeType"`
							Data     string `json:"data"`
						} `json:"inlineData"`
					} `json:"parts"`
				} `json:"content"`
			} `json:"candidates"`
			UsageMetadata *struct {
				ThoughtsTokenCount int `json:"thoughtsTokenCount"`
			} `json:"usageMetadata"`
		}
		if err := json.Unmarshal(b, &got); err != nil {
			t.Fatalf("unmarshal: %v", err)
		}
		if len(got.Candidates) != 1 || len(got.Candidates[0].Content.Parts) != 3 {
			t.Fatalf("unexpected parts: %s", string(b))
		}
		parts := got.Candidates[0].Content.Parts
		if !parts[0].Thought || parts[0].Text != "Thinking step." {
			t.Fatalf("parts[0] = %+v, want thought part", parts[0])
		}
		if parts[1].Thought || parts[1].Text != "Visible answer." {
			t.Fatalf("parts[1] = %+v, want visible text part", parts[1])
		}
		if parts[2].InlineData == nil || parts[2].InlineData.MimeType != "image/png" || parts[2].InlineData.Data != "iVBORw0KGgo=" {
			t.Fatalf("parts[2] = %+v, want inline image data", parts[2])
		}
		if got.UsageMetadata == nil || got.UsageMetadata.ThoughtsTokenCount != 7 {
			t.Fatalf("ThoughtsTokenCount = %+v, want 7", got.UsageMetadata)
		}
	})

	t.Run("refusal fallback and groq reasoning field", func(t *testing.T) {
		refusal := "I cannot help with that."
		resp := &models.ChatCompletionResponse{
			ID:    "resp-2",
			Model: "qwen/qwen3-32b",
			Choices: []models.Choice{{
				Index: 0,
				Message: models.Message{
					Role:      "assistant",
					Content:   json.RawMessage(`null`),
					Refusal:   &refusal,
					Reasoning: "Policy check",
				},
				FinishReason: "stop",
			}},
		}
		b, err := translator().ResponseFromCanonical(resp)
		if err != nil {
			t.Fatalf("ResponseFromCanonical: %v", err)
		}
		var got struct {
			Candidates []struct {
				Content struct {
					Parts []struct {
						Thought bool   `json:"thought"`
						Text    string `json:"text"`
					} `json:"parts"`
				} `json:"content"`
			} `json:"candidates"`
		}
		if err := json.Unmarshal(b, &got); err != nil {
			t.Fatalf("unmarshal: %v", err)
		}
		if len(got.Candidates) != 1 || len(got.Candidates[0].Content.Parts) != 2 {
			t.Fatalf("unexpected parts: %s", string(b))
		}
		if !got.Candidates[0].Content.Parts[0].Thought || got.Candidates[0].Content.Parts[0].Text != "Policy check" {
			t.Fatalf("expected thought part first, got %+v", got.Candidates[0].Content.Parts[0])
		}
		if got.Candidates[0].Content.Parts[1].Text != refusal {
			t.Fatalf("expected refusal text, got %+v", got.Candidates[0].Content.Parts[1])
		}
	})
}
