package pii

import (
	"context"
	"encoding/json"
	"math/rand"
	"reflect"
	"strings"
	"syscall"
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
	for range 20_000 {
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

// longTextLimit is far above what a slow machine needs for a text of the length
// that the tests here use, when the time grows in proportion to the length.
const longTextLimit = 5 * time.Second

func TestLongTextTakesTimeInProportion(t *testing.T) {
	for name, line := range map[string]string{
		"numbers":     "+1 415 555 1234\n",
		"identifiers": "+1 415 555 1234 3f2504e0-4f89-41d3-9a0c-0305e82c3301\n",
	} {
		text := strings.Repeat(line, 64<<10/len(line))
		quoted, _ := json.Marshal(text)
		arguments, _ := json.Marshal(map[string]string{"note": text})
		for _, remediation := range []string{"block", "redact"} {
			for where, message := range map[string]models.Message{
				"content":   {Role: "user", Content: quoted},
				"arguments": {Role: "assistant", ToolCalls: []models.ToolCall{{ID: "c", Type: "function", Function: models.FunctionCall{Name: "f", Arguments: string(arguments)}}}},
			} {
				t.Run(name+", "+remediation+", "+where, func(t *testing.T) {
					var start, end syscall.Rusage // processor time: a busy machine does not count
					_ = syscall.Getrusage(syscall.RUSAGE_SELF, &start)
					input := &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Messages: []models.Message{message}}}
					result := New(map[string]interface{}{"remediation": remediation, "entities": []interface{}{"phone"}}).Check(context.Background(), input)
					_ = syscall.Getrusage(syscall.RUSAGE_SELF, &end)
					if took := time.Duration(end.Utime.Nano() - start.Utime.Nano()); result.Err != nil || result.Score == 0 || took > longTextLimit {
						t.Fatalf("after %v: %v, score %v", took, result.Err, result.Score)
					}
				})
			}
		}
	}
}

func TestManyReplacementsTakeTimeInProportion(t *testing.T) {
	const n = 1 << 17
	edits := make([]Detection, n)
	for i := range edits {
		edits[(i*7919)%n] = Detection{Value: "*", Start: i * 8, End: i*8 + 6} // not in order
	}
	start := time.Now()
	got := replaceRanges(strings.Repeat("secret, ", n), edits)
	if took := time.Since(start); took > longTextLimit {
		t.Errorf("took %v", took)
	}
	if got != strings.Repeat("*, ", n) {
		t.Error("the text has other changes than the edits")
	}
}

func TestDetectStopsWhenTheCheckIsOver(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if got := New(nil).detect(ctx, "mail bob@example.com"); len(got) != 0 {
		t.Errorf("got %v after the end of the check, want no match", got)
	}
}
