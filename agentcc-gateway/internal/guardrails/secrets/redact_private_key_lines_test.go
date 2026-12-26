package secrets

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A private key is rewritten once, from its first line to its last: another
// first line in between is part of it.
func TestSecretsRedact_FindsAPrivateKeyOnce(t *testing.T) {
	first, last := "-----BEGIN PRIVATE KEY-----\n", "-----END PRIVATE KEY-----"
	for text, want := range map[string]int{
		strings.Repeat(first, 5):                                1,
		strings.Repeat(first, 5) + last + "\n" + first + last:   2,
		first + last + " and " + first + last + " and " + first: 3,
	} {
		if got := New(nil).detectSpans(context.Background(), text, RemediationRedact); len(got) != want {
			t.Errorf("%d keys in %q, want %d", len(got), text, want)
		}
	}
}

// A keyword at the end of a message asks for the value the next one begins
// with.
func TestSecretsRedact_RewritesTheAnswerToAKeyword(t *testing.T) {
	message := func(text string) models.Message {
		content, _ := json.Marshal(text)
		return models.Message{Role: "user", Content: content}
	}
	for _, tc := range []struct{ asked, answer, want string }{
		{"Please type your password:", "synthetic-value ok", "[REDACTED:password_assign] ok"},
		{"Please type your password: ", "short", "short"},
		{"Please type your name:", "synthetic-value ok", "synthetic-value ok"},
	} {
		input := &guardrails.CheckInput{Action: guardrails.ActionRedact, Request: &models.ChatCompletionRequest{Messages: []models.Message{message(tc.asked), message(tc.answer)}}}
		New(nil).Check(context.Background(), input)
		var got string
		if json.Unmarshal(input.Request.Messages[1].Content, &got); got != tc.want {
			t.Errorf("after %q: %q, want %q", tc.asked, got, tc.want)
		}
	}
}
