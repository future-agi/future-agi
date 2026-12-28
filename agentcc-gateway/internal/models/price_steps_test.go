package models

import (
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func TestPriceCardAt(t *testing.T) {
	step := func(prompt float64, s PriceStep) PriceStep { s.Card = PriceCard{Prompt: prompt}; return s }
	card := PriceCard{Prompt: 1, Source: PriceSourceCatalog, SnapshotID: "s", Steps: &PriceSteps{List: []PriceStep{
		step(3, PriceStep{MinPromptTokens: 200001}),
		step(2, PriceStep{MinPromptTokens: 100001}),
		step(4, PriceStep{UTCStart: 2200, UTCEnd: 130, UTCDays: 1<<time.Monday | 1<<time.Tuesday}),
		step(9, PriceStep{UnknownCondition: true}),
	}}}
	at := func(day, hour, minute int) time.Time { return time.Date(2026, 12, day, hour, minute, 0, 0, time.UTC) }
	for _, tc := range []struct {
		name   string
		tokens int
		at     time.Time // 21 December 2026 is a Monday
		want   float64
	}{
		{"base", 100000, at(21, 12, 0), 1},
		{"first step", 100001, at(21, 12, 0), 2},
		{"below the second step", 200000, at(21, 12, 0), 2},
		{"highest step wins", 200001, at(21, 12, 0), 3},
		{"size wins over time", 200001, at(21, 23, 0), 3},
		{"window opens", 5, at(21, 22, 0), 4},
		{"before the window", 5, at(21, 21, 59), 1},
		{"past midnight", 5, at(22, 1, 29), 4},
		{"window end is exclusive", 5, at(22, 1, 30), 1},
		{"other day", 5, at(23, 23, 0), 1},
		{"another time zone", 5, at(21, 22, 0).In(time.FixedZone("", 5*3600)), 4},
	} {
		got := card.At(tc.tokens, tc.at)
		if got.Prompt != tc.want || got.Source != card.Source || got.SnapshotID != "s" || got.Steps != nil {
			t.Errorf("%s: %+v, want prompt %v", tc.name, got, tc.want)
		}
	}
}

func TestReachableCards(t *testing.T) {
	card := PriceCard{Prompt: 1, Steps: &PriceSteps{List: []PriceStep{{MinPromptTokens: 1000, Card: PriceCard{Prompt: 2}},
		{UTCStart: 100, UTCEnd: 200, Card: PriceCard{Prompt: 3}}, {UnknownCondition: true, Card: PriceCard{Prompt: 4}}}}}
	req := func(content string) *ChatCompletionRequest {
		return &ChatCompletionRequest{Model: "m", Messages: []Message{{Role: "user", Content: json.RawMessage(content)}}}
	}
	for name, tc := range map[string]struct {
		req  *ChatCompletionRequest
		want int
	}{
		"small text":       {req(`"hi"`), 3},
		"small text parts": {req(`[{"type":"text","text":"hi"}]`), 3},
		"long text":        {req(`"` + strings.Repeat("a", 1000) + `"`), 4},
		"file":             {req(`[{"type":"file","file":{"file_id":"f"}}]`), 4},
		"no request":       {nil, 4},
	} {
		if got := len(card.Reachable(tc.req.MaxPromptTokens)); got != tc.want {
			t.Errorf("%s: %d cards, want %d", name, got, tc.want)
		}
	}
}

func TestWithoutUsageIsNeverAboveTheHold(t *testing.T) {
	amount := func(n int64) *int64 { return &n }
	for _, tc := range []struct {
		pricing *AttemptPricing
		want    int64
	}{
		{nil, 0},
		{&AttemptPricing{HoldMicros: 10}, 10},
		{&AttemptPricing{HoldMicros: 10, UnansweredMicros: amount(4)}, 4},
		{&AttemptPricing{HoldMicros: 10, UnansweredMicros: amount(40)}, 10},
		{&AttemptPricing{HoldMicros: 10, UnansweredMicros: amount(0)}, 0},
	} {
		if got := tc.pricing.WithoutUsage(); got != tc.want {
			t.Errorf("%+v: %d, want %d", tc.pricing, got, tc.want)
		}
	}
}
