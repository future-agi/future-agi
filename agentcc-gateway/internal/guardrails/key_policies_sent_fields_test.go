package guardrails

import (
	"context"
	"encoding/json"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Each string of a field is a message of its own behind an empty one. A check
// that reads messages alone gets a field that the projection holds, whole or by
// a line, with all of its strings, and no other.
func TestSentFieldMessages(t *testing.T) {
	message := func(text string) models.Message {
		return models.Message{Role: "user", Content: marshalText(text)}
	}
	others := func(raw ...string) (sent models.SentFields) {
		for _, r := range raw {
			sent.Others = append(sent.Others, json.RawMessage(r))
		}
		return sent
	}
	for name, tc := range map[string]struct {
		sent       models.SentFields
		projection []models.Message // nil reads every field
		want       []string
	}{
		"strings of a list":            {models.SentFields{Stop: json.RawMessage(`["Password:","Username:"]`)}, nil, []string{"", "Password:", "", "Username:"}},
		"one string on two lines":      {others(`"first\nsecond"`), nil, []string{"", "first\nsecond"}},
		"a string in base64":           {others(`"YXNrIGFjbWUgZmlyc3Q="`), nil, []string{"", "YXNrIGFjbWUgZmlyc3Q=", "", "ask acme first"}},
		"a string given twice":         {others(`"again"`, `"again"`), nil, []string{"", "again"}},
		"a setting, every field":       {others(` {"a":"b"}`), nil, []string{"", "a", "", "b"}},
		"a setting, the projection's":  {others(` "b"`), []models.Message{message("b")}, nil},
		"arguments held whole":         {others(`"{\"to\":\"b\"}"`), []models.Message{message(`{"to":"b"}`)}, []string{"", "to", "", "b"}},
		"an object held whole":         {others("{\n\"to\":\"b\"\n}"), []models.Message{message("{\n\"to\":\"b\"\n}")}, []string{"", "to", "", "b"}},
		"a text joined with another":   {others(`"first\nsecond"`), []models.Message{message("name\nfirst\nsecond\nrest")}, []string{"", "first\nsecond"}},
		"one string of an object":      {others(`{"enum":["b","c"]}`), []models.Message{message("name\nb")}, []string{"", "b"}},
		"an object that shares a line": {others("{\n\"to\":\"b\"\n}"), []models.Message{message("{\n\"other\":1\n}")}, nil},
		"a text held nowhere":          {others(`"b"`), []models.Message{message("c")}, nil},
		"a projection with no text":    {others(`"b"`), []models.Message{}, nil},
	} {
		var held map[string]struct{}
		if tc.projection != nil {
			held = projectionExactTexts(tc.projection)
		}
		msgs, err := sentFieldMessages(context.Background(), tc.sent, held)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		var got []string
		for _, m := range msgs {
			got = append(got, messageTexts(m)...)
		}
		if !slices.Equal(got, tc.want) {
			t.Errorf("%s: %q, want %q", name, got, tc.want)
		}
	}
}
