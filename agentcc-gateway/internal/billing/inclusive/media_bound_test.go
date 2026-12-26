package inclusive

import (
	"encoding/base64"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing/mediabound"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestBoundPricesFileAudioAndVideoInputs(t *testing.T) {
	q := &models.InclusivePrice{
		Model:        "google/gemini-3.1-pro-preview",
		ContextLimit: 100000,
		Prompt:       "0.000002",
		Completion:   "0.000012",
		Image:        "0.000002",
		StepFrom:     50000,
		StepInput:    "0.000004",
		StepOutput:   "0.000018",
		StepImage:    "0.000004",
	}
	out := 1000
	textHold, err := Bound(&models.ChatCompletionRequest{
		Model:     q.Model,
		MaxTokens: &out,
		Messages:  []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	}, q)
	if err != nil {
		t.Fatalf("text bound: %v", err)
	}

	minimalPDF := base64.StdEncoding.EncodeToString([]byte(
		"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n" +
			"2 0 obj<</Type/Pages/Count 2/Kids[3 0 R 4 0 R]>>endobj\n" +
			"3 0 obj<</Type/Page/Parent 2 0 R>>endobj\n" +
			"4 0 obj<</Type/Page/Parent 2 0 R>>endobj\n" +
			"trailer\n<</Size 5/Root 1 0 R>>\nstartxref\n0\n%%EOF\n",
	))
	for name, content := range map[string]string{
		"audio":      `[{"type":"input_audio","input_audio":{"data":"QUJD","format":"wav"}}]`,
		"video_url":  `[{"type":"video_url","video_url":{"url":"https://example.com/clip.mp4"}}]`,
		"inline_pdf": `[{"type":"file","file":{"filename":"doc.pdf","file_data":"data:application/pdf;base64,` + minimalPDF + `"}}]`,
		"url_file":   `[{"type":"file","file":{"file_id":"file_123"}}]`,
	} {
		t.Run(name, func(t *testing.T) {
			hold, err := Bound(&models.ChatCompletionRequest{
				Model:     q.Model,
				MaxTokens: &out,
				Messages:  []models.Message{{Role: "user", Content: json.RawMessage(content)}},
			}, q)
			if err != nil {
				t.Fatalf("%s bound failed: %v", name, err)
			}
			if hold <= textHold {
				t.Fatalf("%s hold = %d, want > text hold %d (step rate applied)", name, hold, textHold)
			}
		})
	}

	// Inline 2-page PDF carries the 2-page reading fee rather than the full 1,000-page cap.
	pdfHold, err := Bound(&models.ChatCompletionRequest{
		Model:     q.Model,
		MaxTokens: &out,
		Messages: []models.Message{{
			Role:    "user",
			Content: json.RawMessage(`[{"type":"file","file":{"filename":"doc.pdf","file_data":"data:application/pdf;base64,` + minimalPDF + `"}}]`),
		}},
	}, q)
	if err != nil {
		t.Fatalf("inline pdf bound: %v", err)
	}
	audioHold, err := Bound(&models.ChatCompletionRequest{
		Model:     q.Model,
		MaxTokens: &out,
		Messages: []models.Message{{
			Role:    "user",
			Content: json.RawMessage(`[{"type":"input_audio","input_audio":{"data":"QUJD","format":"wav"}}]`),
		}},
	}, q)
	if err != nil {
		t.Fatalf("audio bound: %v", err)
	}
	wantFee := mediabound.ReadingFeeMicros(2, mediabound.ModelRow{NoFiles: true})
	if diff := pdfHold - audioHold; diff != wantFee {
		t.Errorf("inline 2-page PDF fee delta = %d, want %d", diff, wantFee)
	}

	// Lyria still refuses non-text media inputs, and unknown part types still fail.
	lyria := &models.InclusivePrice{Model: "google/lyria-3-pro-preview", Generation: "0.08"}
	if _, err := Bound(&models.ChatCompletionRequest{
		Model: lyria.Model,
		Messages: []models.Message{{
			Role:    "user",
			Content: json.RawMessage(`[{"type":"input_audio","input_audio":{"data":"QUJD","format":"wav"}}]`),
		}},
	}, lyria); err == nil {
		t.Error("Lyria accepted audio input, want refusal")
	}
	if _, err := Bound(&models.ChatCompletionRequest{
		Model:     q.Model,
		MaxTokens: &out,
		Messages: []models.Message{{
			Role:    "user",
			Content: json.RawMessage(`[{"type":"unknown_media","payload":{}}]`),
		}},
	}, q); err == nil {
		t.Error("unknown media part type accepted, want refusal")
	}
}
