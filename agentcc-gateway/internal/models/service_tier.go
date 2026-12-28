package models

import (
	"encoding/json"
	"strings"
)

// ServiceTierStandard is the tier of an answer that ran at the listed price.
const ServiceTierStandard = "standard"

// AnthropicServiceTier is the tier that Anthropic's usage states: its speed and where
// the model ran, joined by "+" when both have a price of their own. "" means that the
// usage has neither field. Anthropic's own service_tier is no price: it says whether
// the call used reserved capacity.
func AnthropicServiceTier(speed, geo json.RawMessage) string {
	speedText, geoText := stringOf(speed), stringOf(geo)
	if speedText == "" && geoText == "" {
		return ""
	}
	var tiers []string
	if speedText != "" && speedText != ServiceTierStandard {
		tiers = append(tiers, speedText)
	}
	if geoText == "us" {
		tiers = append(tiers, geoText)
	}
	if len(tiers) == 0 {
		return ServiceTierStandard
	}
	return strings.Join(tiers, "+")
}

// AnsweredTier is the service tier that this chunk names, "" for none.
func (c *StreamChunk) AnsweredTier() string {
	if c.ServiceTier != "" {
		return c.ServiceTier
	}
	if tier := stringOf(c.Extra["service_tier"]); tier != "" {
		return tier
	}
	if c.Usage != nil {
		return c.Usage.ServiceTier
	}
	return ""
}

// AnsweredTierOf is the service tier that response, a chat answer or a chunk of one,
// names, "" for none.
func AnsweredTierOf(response any) string {
	switch r := response.(type) {
	case *ChatCompletionResponse:
		if r != nil {
			return r.ServiceTier
		}
	case *StreamChunk:
		if r != nil {
			return r.AnsweredTier()
		}
	}
	return ""
}

// UsageAtTier is the usage of r with the service tier that r names, a copy when the
// usage does not have it yet.
func (r *ChatCompletionResponse) UsageAtTier() *Usage {
	if r == nil {
		return nil
	}
	if r.Usage == nil || r.Usage.ServiceTier != "" || r.ServiceTier == "" {
		return r.Usage
	}
	named := *r.Usage
	named.ServiceTier = r.ServiceTier
	return &named
}

// LaterText is later when it is a JSON string that is not empty, else earlier: a null
// or an unknown value takes back nothing.
func LaterText(earlier, later json.RawMessage) json.RawMessage {
	if stringOf(later) == "" {
		return earlier
	}
	return later
}

// stringOf is a JSON string, "" for another value or none.
func stringOf(raw json.RawMessage) string {
	var text string
	if len(raw) == 0 || json.Unmarshal(raw, &text) != nil {
		return ""
	}
	return text
}
