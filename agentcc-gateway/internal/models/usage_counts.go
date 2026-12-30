package models

import (
	"encoding/json"
	"math"
	"strconv"
	"strings"
)

// NewUsage preserves the provider's counter presence, including explicit zero.
// A nil or negative counter is not a measurement. Total-only, cache-only and
// unflagged Usage literals cannot establish either input/output dimension.
func NewUsage(prompt, completion *int) *Usage {
	u := &Usage{}
	if prompt != nil {
		u.PromptTokens = *prompt
		u.promptReported = *prompt >= 0
	}
	if completion != nil {
		u.CompletionTokens = *completion
		u.completionReported = *completion >= 0
	}
	u.TotalTokens = u.PromptTokens + u.CompletionTokens
	return u
}

// SetCompletionTokenFloor retains a measured output component while leaving
// the missing dimension unmeasured. Only adapters with actual evidence call it.
func (u *Usage) SetCompletionTokenFloor(floor int) {
	u.completionFloor = max(u.completionFloor, floor)
	u.CompletionTokens = max(u.CompletionTokens, u.completionFloor)
	if u.completionFloor > 0 {
		u.TotalTokens = max(u.TotalTokens, max(0, u.PromptTokens)+u.CompletionTokens)
	}
}

// EstimateCompletionTokens fills the missing candidates dimension on a copy
// of provider usage, retaining the measured floor and explicit provenance.
func (u *Usage) EstimateCompletionTokens(estimate int) {
	u.CompletionTokens = u.completionFloor + max(0, estimate)
	u.completionReported = true
	u.Estimated = true
}

// CompletionTokenFloor is added to the estimate of the missing candidates,
// never substituted for a complete measured output count.
func (u *Usage) CompletionTokenFloor() int {
	if u == nil {
		return 0
	}
	return u.completionFloor
}

// MarkOutputPending marks a prompt-only report sent at a stream's start,
// before the output whose count a later event reports (Anthropic's
// message_start). Its missing output is not unreported but still to come, so
// a stream cut before that count is estimated on the output it relayed.
func (u *Usage) MarkOutputPending() { u.outputPending = true }

// OutputPending reports a stream-start report whose output count has not
// arrived: no output measured, not even a floor. Any later report ends it
// (MergeUsage keeps the newer report's flag), even one without an output
// count, so a stream whose last event reported only a total keeps that report.
func (u *Usage) OutputPending() bool {
	return u != nil && u.outputPending && !u.HasCompletionTokens() && u.completionFloor == 0
}

// MeasuredUsage is for producers that already know both counts are present.
// Wire adapters should use NewUsage with decoded pointers instead. Estimates
// also use this constructor, but must set Estimated to retain their provenance.
func MeasuredUsage(prompt, completion int) *Usage {
	return NewUsage(&prompt, &completion)
}

// AddTokenCount folds separately reported cache/reasoning tokens into a known
// input/output count. The extra dimension alone does not prove the base count.
func AddTokenCount(base *int, extra int) *int {
	if base == nil || *base < 0 {
		return base
	}
	total := *base + extra
	return &total
}

// MaxTokenCount merges cumulative stream counters without inventing zero for
// an absent dimension. Neither input is mutated.
func MaxTokenCount(previous, next *int) *int {
	if previous == nil || *previous < 0 {
		return next
	}
	if next == nil || *next < 0 || *previous > *next {
		return previous
	}
	return next
}

// ReportedCount is a token count as a provider wrote it: 1200, 1200.0 or "1200". Any
// other value is no count, and never an error: a usage that cannot be read does not cost
// the answer beside it.
type ReportedCount struct{ value *int }

func (c *ReportedCount) UnmarshalJSON(data []byte) error {
	c.value = nil
	text := string(data)
	var quoted string
	if json.Unmarshal(data, &quoted) == nil {
		text = strings.TrimSpace(quoted)
	}
	n, err := strconv.ParseFloat(text, 64)
	if err != nil || n != math.Trunc(n) || math.Abs(n) > 1<<53 {
		return nil
	}
	count := int(n)
	c.value = &count
	return nil
}

// Pointer is the count, or nil when there is none.
func (c ReportedCount) Pointer() *int { return c.value }

// Int is the count, or 0 when there is none.
func (c ReportedCount) Int() int {
	if c.value == nil || *c.value < 0 {
		return 0
	}
	return *c.value
}

// ReportedUsage is the usage with these counts, and with total when that is more than 0.
func ReportedUsage(prompt, completion, total ReportedCount) *Usage {
	u := NewUsage(prompt.Pointer(), completion.Pointer())
	if total.Int() > 0 {
		u.TotalTokens = total.Int()
	}
	return u
}

// CountThinkingAsOutput adds to the output the thinking tokens of a provider that counts
// them in total_tokens only. The provider's own count of them is taken when it states one,
// else what the total holds beyond the input and output. A usage whose counts already add
// up stays as it is.
//
// Without an output count, only a terminal reading (one no output can follow) takes the
// output from the total. The total of an earlier one can lag, so the output stays
// unmeasured there and the stated thinking is its floor.
func (u *Usage) CountThinkingAsOutput(terminal bool) {
	if u == nil || !u.promptReported || u.TotalTokens <= u.PromptTokens {
		return
	}
	beyond := u.TotalTokens - u.PromptTokens - max(0, u.CompletionTokens)
	if beyond <= 0 {
		return
	}
	u.ParseDetails()
	stated := u.CompletionDetails.ReasoningTokens
	switch {
	case u.completionReported && stated > 0:
		u.CompletionTokens += min(beyond, stated)
	case u.completionReported:
		u.CompletionTokens += beyond
		u.CompletionDetails.ReasoningTokens = beyond
	case terminal:
		u.CompletionTokens = beyond
		u.completionReported = true
	case stated > 0:
		u.SetCompletionTokenFloor(min(beyond, stated))
	}
	u.MergeDetails()
}
