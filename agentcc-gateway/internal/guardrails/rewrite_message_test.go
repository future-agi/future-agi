package guardrails

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func findSubstringEdits(needle, token string) func(string) []TextEdit {
	return func(text string) []TextEdit {
		var edits []TextEdit
		for offset := 0; offset < len(text); {
			idx := strings.Index(text[offset:], needle)
			if idx < 0 {
				break
			}
			start := offset + idx
			edits = append(edits, TextEdit{Start: start, End: start + len(needle), Token: token})
			offset = start + len(needle)
		}
		return edits
	}
}

func TestRewriteMessageCustomToolFreeText(t *testing.T) {
	t.Run("rewrites free text preserving type and surrounding bytes", func(t *testing.T) {
		raw := `{"role":"assistant","content":"contact: alice@example.com","tool_calls":[{"id":"c1","type":"custom","custom":{"name":"run_code","input":"  to: alice@example.com\nsend(alice@example.com)  "}}]}`
		var msg models.Message
		if err := json.Unmarshal([]byte(raw), &msg); err != nil {
			t.Fatal(err)
		}

		RewriteMessage(context.Background(), &msg, findSubstringEdits("alice@example.com", "[EMAIL]"))

		if msg.ToolCalls[0].Type != models.ToolTypeCustom {
			t.Fatalf("type = %q, want %q", msg.ToolCalls[0].Type, models.ToolTypeCustom)
		}
		const wantArgs = "  to: [EMAIL]\nsend([EMAIL])  "
		if got := msg.ToolCalls[0].Function.Arguments; got != wantArgs {
			t.Fatalf("arguments = %q, want %q", got, wantArgs)
		}
		if got := string(msg.Content); got != `"contact: [EMAIL]"` {
			t.Fatalf("content = %s, want %q", got, "contact: [EMAIL]")
		}
		encoded, err := json.Marshal(msg)
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(encoded), `"type":"custom"`) || !strings.Contains(string(encoded), `"input":"  to: [EMAIL]\nsend([EMAIL])  "`) {
			t.Fatalf("unexpected encoded message: %s", encoded)
		}
	})

	t.Run("merges overlapping edits in free text", func(t *testing.T) {
		msg := models.Message{
			Role: "assistant",
			ToolCalls: []models.ToolCall{{
				ID:       "c1",
				Type:     models.ToolTypeCustom,
				Function: models.FunctionCall{Name: "run_code", Arguments: "send abcdef now"},
			}},
		}
		RewriteMessage(context.Background(), &msg, func(text string) []TextEdit {
			start := strings.Index(text, "abcdef")
			return []TextEdit{
				{Start: start + 2, End: start + 6, Token: "[LATE]"},
				{Start: start, End: start + 4, Token: "[FIRST]"},
			}
		})
		if got := msg.ToolCalls[0].Function.Arguments; got != "send [FIRST] now" {
			t.Fatalf("arguments = %q, want %q", got, "send [FIRST] now")
		}
	})

	t.Run("leaves unmatched free text and overly nested input untouched", func(t *testing.T) {
		for _, args := range []string{
			"  plain: command --flag  ",
			strings.Repeat("{", MaxArgumentsDepth+1) + "alice@example.com",
		} {
			msg := models.Message{
				Role: "assistant",
				ToolCalls: []models.ToolCall{{
					ID:       "c1",
					Type:     models.ToolTypeCustom,
					Function: models.FunctionCall{Name: "run_code", Arguments: args},
				}},
			}
			RewriteMessage(context.Background(), &msg, findSubstringEdits("alice@example.com", "[EMAIL]"))
			if got := msg.ToolCalls[0].Function.Arguments; got != args {
				t.Fatalf("arguments = %q, want unchanged %q", got, args)
			}
		}
	})
}
