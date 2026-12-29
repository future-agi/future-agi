package guardrails

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

var falcon = regexp.MustCompile(`\bfalcon\b`)

// falconCheck finds a word in an answer, and masks it when it is told to. It keeps the
// texts of the choices of each answer that it read.
type falconCheck struct {
	masks bool
	seen  *[][]string
}

func (falconCheck) Name() string { return "falcon" }

func (falconCheck) Stage() Stage { return StagePost }

func (c falconCheck) MutatesInput() bool { return c.masks }

func (c falconCheck) Check(_ context.Context, input *CheckInput) *CheckResult {
	var texts []string
	found := 0
	for i := range input.Response.Choices {
		message := &input.Response.Choices[i].Message
		text, _ := ContentText(message.Content)
		texts = append(texts, text)
		if matches := len(falcon.FindAllString(text, -1)); matches > 0 {
			found += matches
			if c.masks {
				message.Content, _ = json.Marshal(falcon.ReplaceAllString(text, "***"))
			}
		}
	}
	*c.seen = append(*c.seen, texts)
	return &CheckResult{Pass: found == 0, Score: float64(found) / 4}
}

// falconTextCheck is falconCheck with the mark of a check that reads each message.
type falconTextCheck struct{ falconCheck }

func (falconTextCheck) ChecksMessageTexts() {}

// answerWithMessages is an answer of one choice, whose content has texts joined with sep.
func answerWithMessages(sep string, texts ...string) *CheckInput {
	content, _ := json.Marshal(strings.Join(texts, sep))
	return &CheckInput{Response: &models.ChatCompletionResponse{Choices: []models.Choice{{
		Message:      models.Message{Role: "assistant", Content: content},
		MessageTexts: texts,
	}}}}
}

// A check with the mark reads the joined text and each message, in inputs of their own.
// Every other check reads the answer once. The answer keeps its one choice and its text.
func TestRunCheckReadsEachMessage(t *testing.T) {
	marked := func(c falconCheck) Guardrail { return falconTextCheck{c} }
	for _, tc := range []struct {
		name  string
		check func(falconCheck) Guardrail
		sep   string
		texts []string
		score float64
		seen  [][]string
	}{
		{"in the second message", marked, "", []string{"my", "falcon"}, 0.25, [][]string{{"myfalcon"}, {"my", "falcon"}}},
		{"across messages", marked, "", []string{"a fal", "con"}, 0.25, [][]string{{"a falcon"}, {"a fal", "con"}}},
		{"in both readings", marked, "", []string{"falcon ", "falcon"}, 0.5, [][]string{{"falcon falcon"}, {"falcon ", "falcon"}}},
		{"in more of one reading", marked, "", []string{"falcon", "falcon"}, 0.5, [][]string{{"falconfalcon"}, {"falcon", "falcon"}}},
		{"in none", marked, "", []string{"my", "owl"}, 0, [][]string{{"myowl"}, {"my", "owl"}}},
		{"one message", marked, "", []string{"falcon"}, 0.25, [][]string{{"falcon"}}},
		{"across messages on lines of their own", marked, "\n", []string{"a fal", "con"}, 0.25, [][]string{{"a fal\ncon"}, {"a falcon"}, {"a fal", "con"}}},
		{"in the text view of a key policy", func(c falconCheck) Guardrail { return selectedTextCheck{falconTextCheck{c}} }, "",
			[]string{"my", "falcon"}, 0.25, [][]string{{"myfalcon"}, {"my", "falcon"}}},
		{"without the mark", func(c falconCheck) Guardrail { return c }, "", []string{"my", "falcon"}, 0, [][]string{{"myfalcon"}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var seen [][]string
			input := answerWithMessages(tc.sep, tc.texts...)
			content := string(input.Response.Choices[0].Message.Content)
			result := runCheck(context.Background(), tc.check(falconCheck{seen: &seen}), input)
			if result.Score != tc.score || result.Pass != (tc.score == 0) {
				t.Errorf("result %+v, want the score %v", result, tc.score)
			}
			if !reflect.DeepEqual(seen, tc.seen) {
				t.Errorf("read %q, want %q", seen, tc.seen)
			}
			choices := input.Response.Choices
			if len(choices) != 1 || string(choices[0].Message.Content) != content || !slices.Equal(choices[0].MessageTexts, tc.texts) {
				t.Errorf("the answer is now %+v", choices)
			}
		})
	}
}

// What a check rewrites in either reading is in the content and in the texts of the
// messages, for the checks after it.
func TestRunCheckPutsRewritesTogether(t *testing.T) {
	for _, tc := range []struct {
		name        string
		texts, want []string
	}{
		{"in the second message", []string{"my", "falcon flies"}, []string{"my", "*** flies"}},
		{"in some messages of each reading", []string{"falcon ", "x", "falcon", " falcon"}, []string{"*** ", "x", "***", " ***"}},
		{"across messages", []string{"a fal", "con, my", "falcon"}, []string{"a ***, my", "***"}},
		{"across the first of three", []string{"fal", "con", " and an owl"}, []string{"***", " and an owl"}},
		{"in none", []string{"my", "owl"}, []string{"my", "owl"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var seen [][]string
			input := answerWithMessages("", tc.texts...)
			check := falconTextCheck{falconCheck{masks: true, seen: &seen}}
			result := (&GuardrailPlugin{}).runOrgCheck(context.Background(), check, input, time.Minute, false)
			choices := input.Response.Choices
			if len(choices) != 1 || !slices.Equal(choices[0].MessageTexts, tc.want) {
				t.Fatalf("the answer is %+v, want the messages %q", choices, tc.want)
			}
			if text, _ := ContentText(choices[0].Message.Content); text != strings.Join(tc.want, "") {
				t.Errorf("content %q, want %q", text, strings.Join(tc.want, ""))
			}
			if rewritten := !slices.Equal(tc.texts, tc.want); result.Err != nil || result.InputRewritten != rewritten {
				t.Errorf("result %+v, want a rewrite: %t", result, rewritten)
			}
		})
	}
}

// Each copy of an input has message texts of its own: what is written into them does not
// change the answer that the copy was made of.
func TestInputCopiesOwnTheirMessageTexts(t *testing.T) {
	for _, tc := range []struct {
		name string
		copy func(*CheckInput) (*CheckInput, error)
	}{
		{"a check's own input", cloneCheckInput},
		{"the input of an async check", func(input *CheckInput) (*CheckInput, error) { return snapshot(input), nil }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			input := answerWithMessages("", "my", "falcon")
			owned, err := tc.copy(input)
			if err != nil {
				t.Fatal(err)
			}
			want := []string{"my", "falcon"}
			texts := owned.Response.Choices[0].MessageTexts
			if !slices.Equal(texts, want) {
				t.Fatalf("the copy has the messages %q, want %q", texts, want)
			}
			texts[1] = "owl"
			if got := input.Response.Choices[0].MessageTexts; !slices.Equal(got, want) {
				t.Errorf("the answer now has the messages %q, want %q", got, want)
			}
		})
	}
}

// Of two results the one that says more against the answer counts. A failed run counts
// unless the other one found something.
func TestGraverResult(t *testing.T) {
	pass, low, high := &CheckResult{Pass: true}, &CheckResult{Score: 0.2}, &CheckResult{Score: 0.8}
	rejected, failed := &CheckResult{}, &CheckResult{Score: 1, Err: errors.New("no answer")}
	for i, tc := range []struct{ first, next, want *CheckResult }{
		{pass, pass, pass},
		{pass, low, low},
		{low, high, high},
		{high, low, high},
		{high, rejected, rejected},
		{rejected, high, rejected},
		{pass, failed, failed},
		{low, failed, low},
		{failed, high, failed},
		{pass, nil, nil},
	} {
		if got := graver(tc.first, tc.next); got != tc.want {
			t.Errorf("case %d: %+v, want %+v", i, got, tc.want)
		}
	}
}
