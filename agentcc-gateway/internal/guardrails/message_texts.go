package guardrails

import (
	"context"
	"encoding/json"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// MessageTextChecker is implemented by checks that look for something in the text of an
// answer, wherever it stands. A client reads an answer of several messages (the Responses
// API) in two ways: message by message, and as the one text that the SDKs join them to.
// Such a check reads both (runCheck). Every other check reads the answer once, as it is:
// one that judges its shape or its fields, or that sends it out of the gateway.
type MessageTextChecker interface {
	// ChecksMessageTexts marks the check.
	ChecksMessageTexts()
}

// runCheck runs g on input. Where the answer has a choice with several messages, a
// MessageTextChecker also reads each of them by itself, and all of them joined when the
// content has them in another form. These readings are inputs of their own: the answer
// keeps its choices. The result is the gravest one, and what g rewrote in any reading is
// put together in the choice.
func runCheck(ctx context.Context, g Guardrail, input *CheckInput) *CheckResult {
	at := choiceWithMessages(g, input)
	if at < 0 {
		return g.Check(ctx, input)
	}
	choice := &input.Response.Choices[at]
	texts := choice.MessageTexts
	joined := strings.Join(texts, "")
	content, _ := ContentText(choice.Message.Content)

	first := *input
	first.Settled = nil // the other readings are still to come
	result := g.Check(ctx, &first)
	if checkResultError(result) != nil {
		return result
	}
	var whole string // the joined text, as g left it
	if content == joined {
		whole, _ = ContentText(choice.Message.Content)
	} else {
		left, next := checkTexts(ctx, g, input, []string{joined})
		whole, result = left[0], graver(result, next)
	}
	read, next := checkTexts(ctx, g, input, texts)
	result = graver(result, next)
	if checkResultError(result) != nil || whole == joined && slices.Equal(read, texts) {
		return result
	}
	merged, apart := mergeRewrites(texts, read, whole)
	if !apart {
		merged, next = checkTexts(ctx, g, input, merged)
		result = graver(result, next)
	}
	choice.Message.Content, _ = json.Marshal(strings.Join(merged, ""))
	choice.MessageTexts = merged
	return result
}

// choiceWithMessages is the index of the choice in the answer of input whose messages g
// reads by themselves, or -1.
func choiceWithMessages(g Guardrail, input *CheckInput) int {
	if view, ok := g.(selectedTextCheck); ok {
		g = view.Guardrail
	}
	if _, ok := g.(MessageTextChecker); !ok || input == nil || input.Response == nil {
		return -1
	}
	return slices.IndexFunc(input.Response.Choices, func(c models.Choice) bool { return len(c.MessageTexts) > 1 })
}

// checkTexts runs g on an answer that has each of texts as a choice, and returns them as
// g left them. g reads the request with the answer itself, so here it gets its model only.
func checkTexts(ctx context.Context, g Guardrail, input *CheckInput, texts []string) ([]string, *CheckResult) {
	in, answer := *input, *input.Response
	in.Settled, in.InspectionRequest = nil, nil
	if input.Request != nil {
		in.Request = &models.ChatCompletionRequest{Model: input.Request.Model}
	}
	choices := make([]models.Choice, len(texts))
	for i, text := range texts {
		content, _ := json.Marshal(text) // a string always encodes
		choices[i] = models.Choice{Index: i, Message: models.Message{Role: "assistant", Content: content}}
	}
	answer.Choices = choices
	in.Response = &answer
	result := g.Check(ctx, &in)
	left := make([]string, len(choices))
	for i := range choices {
		left[i], _ = ContentText(choices[i].Message.Content)
	}
	return left, result
}

// graver is the one of two results that says more against the answer: result when they
// say the same. A failed run counts unless the other one found something.
func graver(result, next *CheckResult) *CheckResult {
	switch {
	case checkResultError(result) != nil:
		return result
	case checkResultError(next) != nil:
		if result.Pass {
			return next
		}
		return result
	case gravity(next) > gravity(result):
		return next
	}
	return result
}

// gravity orders results as shouldTrigger reads them: a rejection without a score is over
// every threshold.
func gravity(result *CheckResult) float64 {
	if !result.Pass && result.Score <= 0 {
		return 2
	}
	return result.Score
}

// mergeRewrites puts together what a check made of texts one by one (read) and of all of
// them joined (whole). From both ends, a message that whole has as it was, or as read has
// it, is taken from read. What is left between them, where a rewrite spans messages, is
// one text, as whole has it. apart says that nothing is left.
func mergeRewrites(texts, read []string, whole string) (merged []string, apart bool) {
	from, to := 0, len(texts)
	for ; from < to; from++ {
		rest, ok := strings.CutPrefix(whole, texts[from])
		if !ok {
			rest, ok = strings.CutPrefix(whole, read[from])
		}
		if !ok {
			break
		}
		whole = rest
	}
	for ; from < to; to-- {
		rest, ok := strings.CutSuffix(whole, texts[to-1])
		if !ok {
			rest, ok = strings.CutSuffix(whole, read[to-1])
		}
		if !ok {
			break
		}
		whole = rest
	}
	if from == to && whole == "" {
		return read, true
	}
	return slices.Concat(read[:from], []string{whole}, read[to:]), false
}
