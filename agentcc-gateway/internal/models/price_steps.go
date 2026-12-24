package models

import (
	"encoding/json"
	"math"
	"time"
)

// PriceStep is the card that replaces the base card for a call that meets
// every condition of the step. A zero condition is no condition.
type PriceStep struct {
	// MinPromptTokens is the smallest prompt the step applies to.
	MinPromptTokens int
	// UTCStart and UTCEnd are clock times as HHMM. The end is exclusive, and a
	// window whose end is not after its start runs past midnight.
	UTCStart, UTCEnd int
	// UTCDays has bit 1<<time.Weekday set for each day the step applies on.
	UTCDays uint8
	// UnknownCondition marks a step with a condition the gateway cannot read:
	// a hold counts it, a charge never uses it.
	UnknownCondition bool
	Card             PriceCard
}

// PriceSteps are a card's steps. They are never changed after the card is
// built, so copies of a card share them.
type PriceSteps struct{ List []PriceStep }

func (s *PriceStep) open(at time.Time) bool {
	at = at.UTC()
	if s.UTCDays != 0 && s.UTCDays&(1<<at.Weekday()) == 0 {
		return false
	}
	now := at.Hour()*100 + at.Minute()
	if s.UTCStart < s.UTCEnd {
		return now >= s.UTCStart && now < s.UTCEnd
	}
	return now >= s.UTCStart || now < s.UTCEnd
}

// At is the card a call with promptTokens at that time is charged by: of the
// steps that apply, the one with the highest prompt size, else the base card.
func (p PriceCard) At(promptTokens int, at time.Time) PriceCard {
	if p.Steps == nil {
		return p
	}
	out, from := p, -1
	for i := range p.Steps.List {
		s := &p.Steps.List[i]
		if s.UnknownCondition || promptTokens < s.MinPromptTokens || s.MinPromptTokens <= from || !s.open(at) {
			continue
		}
		out, from = s.Card, s.MinPromptTokens
	}
	out.Source, out.SnapshotID, out.Steps = p.Source, p.SnapshotID, nil
	return out
}

// Reachable is every card a request can be charged by: the base card and each
// step its prompt can reach, at any time of day. maxPrompt is the size of the
// prompt (billing.Reachable), asked for only when a step has a prompt size.
func (p PriceCard) Reachable(maxPrompt func() int) []PriceCard {
	cards := []PriceCard{p}
	if p.Steps == nil {
		return cards
	}
	for _, s := range p.Steps.List {
		if s.MinPromptTokens == 0 || maxPrompt() >= s.MinPromptTokens {
			cards = append(cards, s.Card)
		}
	}
	return cards
}

// DearestOutput is the highest price of one output token of any kind.
func (p PriceCard) DearestOutput() float64 {
	return max(p.Completion, p.ImageOutput, p.AudioOutput)
}

// MaxPromptTokens is a ceiling on r's prompt: a token is at least one byte of
// the request, and a part that is not text can hold any number of tokens. It
// encodes r, so a caller with several cards asks once.
func (r *ChatCompletionRequest) MaxPromptTokens() int {
	if r == nil {
		return math.MaxInt
	}
	for _, msg := range r.Messages {
		var parts []struct {
			Type string `json:"type"`
		}
		if json.Unmarshal(msg.Content, &parts) != nil {
			continue // a string, or no content
		}
		for _, part := range parts {
			if part.Type != "text" {
				return math.MaxInt
			}
		}
	}
	body, err := json.Marshal(r)
	if err != nil {
		return math.MaxInt
	}
	return len(body)
}
