package guardrails_test

import (
	"context"
	"encoding/json"
	"reflect"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/hallucination"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/language"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/leakage"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/sysprompt"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/topic"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestMultipartContentVerdicts(t *testing.T) {
	checks := []struct {
		check         guardrails.Guardrail
		first, second string
	}{
		{language.New(map[string]interface{}{"allowed_scripts": []interface{}{"latin"}}), "Как", "дела"},
		{topic.New(map[string]interface{}{
			"forbidden_topics": []interface{}{
				map[string]interface{}{"name": "sports", "keywords": []interface{}{"tennis scores"}},
			},
		}), "tennis", "scores"},
		{hallucination.New(nil), "fictional", "study"},
		{leakage.New(nil), "internal server", "error"},
		{sysprompt.New(nil), "beginning of", "conversation"},
	}
	ctx := context.Background()
	for _, tc := range checks {
		t.Run(tc.check.Name(), func(t *testing.T) {
			checkContent := func(content interface{}) *guardrails.CheckResult {
				t.Helper()
				raw, err := json.Marshal(content)
				if err != nil {
					t.Fatal(err)
				}
				msg := models.Message{Role: "user", Content: raw}
				input := &guardrails.CheckInput{
					Request: &models.ChatCompletionRequest{Messages: []models.Message{msg}},
				}
				if tc.check.Stage() == guardrails.StagePost {
					msg.Role = "assistant"
					input = &guardrails.CheckInput{
						Response: &models.ChatCompletionResponse{Choices: []models.Choice{{Message: msg}}},
					}
				}
				return tc.check.Check(ctx, input)
			}
			plain := checkContent(tc.first + " " + tc.second)
			if plain.Err != nil {
				t.Fatalf("plain text fixture returned an error: %v", plain.Err)
			}
			if plain.Pass || plain.Message == "" {
				t.Fatalf("expected a content verdict for the plain text fixture, got %+v", plain)
			}

			first := map[string]string{"type": "text", "text": tc.first}
			second := map[string]string{"type": "text", "text": tc.second}
			emptyText := map[string]string{"type": "text", "text": ""}
			image := map[string]interface{}{
				"type": "image_url", "image_url": map[string]string{"url": "https://example.invalid/image.png"},
				"text": "ignored image field",
			}
			audio := map[string]interface{}{
				"type": "input_audio", "input_audio": map[string]string{"data": "AA==", "format": "wav"},
				"text": "ignored audio field",
			}
			for _, variant := range []struct {
				name  string
				parts []interface{}
				want  *guardrails.CheckResult
			}{
				{"text parts", []interface{}{first, second}, plain},
				{"mixed parts", []interface{}{first, image, audio, second}, plain},
				{"empty text part", []interface{}{first, emptyText, second}, plain},
				{"image only", []interface{}{image}, &guardrails.CheckResult{Pass: true}},
				{"audio only", []interface{}{audio}, &guardrails.CheckResult{Pass: true}},
				{"empty array", []interface{}{}, &guardrails.CheckResult{Pass: true}},
			} {
				t.Run(variant.name, func(t *testing.T) {
					if got := checkContent(variant.parts); !reflect.DeepEqual(got, variant.want) {
						t.Errorf("got %+v, want %+v", got, variant.want)
					}
				})
			}
		})
	}
}
