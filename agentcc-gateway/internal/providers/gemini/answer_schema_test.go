package gemini

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Gemini answers 400 to a responseSchema with a field that its Schema message
// does not have, such as the additionalProperties of every strict schema. Such
// a schema goes into responseJsonSchema, and only one of the two is sent.
func TestAnswerSchemaThatResponseSchemaCannotHold(t *testing.T) {
	for _, tc := range []struct{ name, schema, want string }{
		{"strict schema", `{"type":"object","properties":{"city":{"type":["string","null"]}},"required":["city"],"additionalProperties":false}`,
			`"responseJsonSchema":{"type":"object","properties":{"city":{"type":["string","null"]}},"required":["city"],"additionalProperties":false}`},
		{"Gemini's own dialect", `{"type":"OBJECT","properties":{"city":{"type":"STRING","nullable":true}}}`,
			`"responseSchema":{"type":"OBJECT","properties":{"city":{"type":"STRING","nullable":true}}}`},
		{"both dialects in one", `{"type":"OBJECT","properties":{"city":{"type":"STRING"}},"additionalProperties":false}`,
			`"responseJsonSchema":{"type":"object","properties":{"city":{"type":"string"}},"additionalProperties":false}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			out, _, _ := translateRequest(&models.ChatCompletionRequest{
				Model:          "gemini-3.8-flash",
				Messages:       []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
				ResponseFormat: &models.ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(`{"name":"city","strict":true,"schema":` + tc.schema + `}`)},
			})
			body, err := json.Marshal(out)
			if err != nil {
				t.Fatal(err)
			}
			if sent := string(body); !strings.Contains(sent, `"responseMimeType":"application/json",`+tc.want) || strings.Count(sent, `Schema":`) != 1 {
				t.Errorf("sent %s, want %s alone", sent, tc.want)
			}
		})
	}
}
