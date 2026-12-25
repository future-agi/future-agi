package pii

import (
	"context"
	"encoding/json"
	"math/rand"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// phoneMatchesOneByOne is validPhoneMatches in its simplest form: it compares
// each match with every identifier in text.
func phoneMatchesOneByOne(text string, matches [][]int) [][]int {
	var valid [][]int
	for _, m := range matches {
		inside := continuesIdentifier(text, m[0], m[1])
		for _, span := range append(uuidSpanPattern.FindAllStringIndex(text, -1), hexTokenPattern.FindAllStringIndex(text, -1)...) {
			inside = inside || m[0] < span[1] && m[1] > span[0]
		}
		if !inside {
			valid = append(valid, m)
		}
	}
	return valid
}

func TestValidPhoneMatches(t *testing.T) {
	phone := New(map[string]interface{}{"entities": []interface{}{"phone"}}).detectors[0].pattern
	pieces := []string{
		"415-555-1234", "+1 415 555 1234", "(415) 555-1234", "+14155551234", "415.555.1234", "555 1234", "+1415555123",
		"3f2504e0-4f89-41d3-9a0c-0305e82c3301", "415-555-1234-41d3-9a0c", "a0305e82c3301", "4155551234567890", "0305e82c3301",
		" ", " ", ", ", "-", ".", "_", "x", "A", "7", "\n", "é", ":", "/",
	}
	r := rand.New(rand.NewSource(1))
	kept, dropped := 0, 0
	for range 50_000 {
		var b strings.Builder
		for range 1 + r.Intn(9) {
			b.WriteString(pieces[r.Intn(len(pieces))])
		}
		text := b.String()
		matches := phone.FindAllStringIndex(text, -1)
		want := phoneMatchesOneByOne(text, matches)
		kept, dropped = kept+len(want), dropped+len(matches)-len(want)
		got := validPhoneMatches(text, matches)
		if len(got) != len(want) || len(want) > 0 && !reflect.DeepEqual(got, want) {
			t.Fatalf("%q: got %v, want %v", text, got, want)
		}
	}
	if kept < 1000 || dropped < 1000 {
		t.Errorf("%d matches kept and %d dropped, want many of both", kept, dropped)
	}
}

// The time of a check grows with the length of the text. The limit is far above
// what a slow machine needs for that, and far below what it needs when each
// match reads the text again.
func TestLongTextTakesTimeInProportion(t *testing.T) {
	for name, line := range map[string]string{
		"phone":      "+1 415 555 1234\n",
		"identifier": "+1 415 555 1234 3f2504e0-4f89-41d3-9a0c-0305e82c3301\n",
		"mixed":      "Bob, bob@example.com, 415-555-1234, 10.1.2.3, https://u:p@h/x, 4111 1111 1111 1111\n",
	} {
		text := strings.Repeat(line, 256<<10/len(line))
		quoted, _ := json.Marshal(text)
		arguments, _ := json.Marshal(map[string]string{"note": text})
		for _, remediation := range []string{"block", "redact"} {
			for where, message := range map[string]models.Message{
				"content":   {Role: "user", Content: quoted},
				"arguments": {Role: "assistant", ToolCalls: []models.ToolCall{{ID: "c", Type: "function", Function: models.FunctionCall{Name: "f", Arguments: string(arguments)}}}},
			} {
				t.Run(name+", "+remediation+", "+where, func(t *testing.T) {
					ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
					defer cancel()
					start := time.Now()
					input := &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Messages: []models.Message{message}}}
					result := New(map[string]interface{}{"remediation": remediation}).Check(ctx, input)
					if result.Err != nil || result.Score == 0 {
						t.Fatalf("after %v: %v, score %v", time.Since(start), result.Err, result.Score)
					}
				})
			}
		}
	}
}

func TestDetectStopsWhenTheCheckIsOver(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if got := New(nil).detect(ctx, "mail bob@example.com"); len(got) != 0 {
		t.Errorf("got %v after the end of the check, want no match", got)
	}
}
