package anthropicfmt

import (
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// UsageUpdate distinguishes an omitted counter from a revision to zero.
type UsageUpdate struct {
	InputTokens              *int `json:"input_tokens"`
	OutputTokens             *int `json:"output_tokens"`
	CacheReadInputTokens     *int `json:"cache_read_input_tokens"`
	CacheCreationInputTokens *int `json:"cache_creation_input_tokens"`
	CacheCreation            *struct {
		FiveMinuteTokens *int `json:"ephemeral_5m_input_tokens"`
		OneHourTokens    *int `json:"ephemeral_1h_input_tokens"`
	} `json:"cache_creation"`
	ServerToolUse *models.ServerToolUsage `json:"server_tool_use"`
}

func (d UsageUpdate) HasInput() bool {
	return d.InputTokens != nil || d.CacheReadInputTokens != nil || d.CacheCreationInputTokens != nil || d.CacheCreation != nil
}

func (d UsageUpdate) Apply(u *Usage) {
	if d.ServerToolUse != nil {
		u.ServerToolUse = d.ServerToolUse
	}
	if d.InputTokens != nil {
		u.InputTokens = *d.InputTokens
	}
	if d.OutputTokens != nil {
		u.OutputTokens = *d.OutputTokens
	}
	if d.CacheReadInputTokens != nil {
		u.CacheReadInputTokens = *d.CacheReadInputTokens
	}
	if d.CacheCreationInputTokens != nil {
		u.CacheCreationInputTokens = *d.CacheCreationInputTokens
	}
	if d.CacheCreation != nil {
		// Do not mutate the breakdown on a previously emitted chunk.
		var c models.CacheCreation
		if u.CacheCreation != nil {
			c = *u.CacheCreation
		}
		if n := d.CacheCreation.FiveMinuteTokens; n != nil {
			c.FiveMinuteTokens = *n
		}
		if n := d.CacheCreation.OneHourTokens; n != nil {
			c.OneHourTokens = *n
		}
		u.CacheCreation = &c
	}
}

// StreamUsageScanner retains just the latest counters, not the relayed body.
type StreamUsageScanner struct {
	counts   Usage
	seen     bool
	finished bool
	model    string
}

// Observe consumes the joined data payload of one SSE event.
func (s *StreamUsageScanner) Observe(data []byte) {
	var ev struct {
		Type    string      `json:"type"`
		Usage   UsageUpdate `json:"usage"`
		Message struct {
			Model string      `json:"model"`
			Usage UsageUpdate `json:"usage"`
		} `json:"message"`
	}
	if json.Unmarshal(data, &ev) != nil {
		return
	}
	d := ev.Usage
	switch ev.Type {
	case "message_start":
		s.model = ev.Message.Model
		d = ev.Message.Usage
	case "message_delta":
		s.finished = s.finished || d.OutputTokens != nil
	default:
		return
	}
	d.Apply(&s.counts)
	s.seen = s.seen || d.HasInput() || d.OutputTokens != nil
}

func (s *StreamUsageScanner) Usage() (*models.Usage, bool) { return s.counts.Canonical(), s.seen }
func (s *StreamUsageScanner) Finished() bool               { return s.finished }
func (s *StreamUsageScanner) Model() string                { return s.model }
