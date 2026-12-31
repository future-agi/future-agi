package common

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestWithJSONWord(t *testing.T) {
	say := func(role, content string) models.Message {
		return models.Message{Role: role, Content: json.RawMessage(content)}
	}
	object := &models.ResponseFormat{Type: "json_object"}
	for _, tc := range []struct {
		name, from string
		format     *models.ResponseFormat
		messages   []models.Message
		at         int // where the added message stands, -1 for none
	}{
		{"no message has the word", "google", object, []models.Message{say("user", `"Two colors."`)}, 0},
		{"behind the client's own instruction", "google", object, []models.Message{say("system", `"Be short."`), say("user", `"Two colors."`)}, 1},
		{"an instruction alone", "google", object, []models.Message{say("system", `"Be short."`)}, 1},
		{"the data of a picture is no word", "google", object, []models.Message{say("user", `[{"type":"text","text":"What is it?"},{"type":"image_url","image_url":{"url":"data:image/png;base64,JSON"}}]`)}, 0},
		{"the word is there", "google", object, []models.Message{say("user", `"Two colors as Json."`)}, -1},
		{"the word is in a part", "google", object, []models.Message{say("user", `[{"type":"text","text":"Two colors"},{"type":"text","text":"in JSON"}]`)}, -1},
		{"a schema needs no word", "google", &models.ResponseFormat{Type: "json_schema"}, []models.Message{say("user", `"Two colors."`)}, -1},
		{"no format", "google", nil, []models.Message{say("user", `"Two colors."`)}, -1},
		{"a chat client", "", object, []models.Message{say("user", `"Two colors."`)}, -1},
		{"a Responses client", "responses", object, []models.Message{say("user", `"Two colors."`)}, -1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			before, _ := json.Marshal(tc.messages)
			got := WithJSONWord(&models.ChatCompletionRequest{TranslatedFrom: tc.from, ResponseFormat: tc.format}, tc.messages)
			if after, _ := json.Marshal(tc.messages); string(after) != string(before) {
				t.Fatalf("the caller's messages were changed: %s", after)
			}
			if tc.at < 0 {
				if len(got) != len(tc.messages) {
					t.Fatalf("a message was added: %+v", got)
				}
				return
			}
			if len(got) != len(tc.messages)+1 || got[tc.at].Role != "system" || string(got[tc.at].Content) != answerInJSON {
				t.Fatalf("messages = %+v, want the added one at %d", got, tc.at)
			}
		})
	}
}
