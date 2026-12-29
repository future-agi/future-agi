package cohere

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Cohere takes the schema of a GenAI client (named "response") inside
// json_object, without its name.
func TestGenAISchemaNameIsNotSentToCohere(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model:          "command-r",
		Messages:       []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		ResponseFormat: &models.ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(`{"name":"response","schema":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}`)},
	}
	out := translateRequest(req)
	body, _ := json.Marshal(out)
	if !strings.Contains(string(body), `"response_format":{"type":"json_object","json_schema":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}`) {
		t.Fatalf("sent %s, want the schema in json_object", body)
	}
	if strings.Contains(string(body), `"response"`) {
		t.Errorf("the schema name was sent: %s", body)
	}
}
