package genaifmt

import (
	"bytes"
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ExtractUsageEvidence is the presence-preserving view of a non-streamed
// native BYOK passthrough body, a reading that closes generation. A
// thinking-only reading does not prove candidates were zero.
func ExtractUsageEvidence(body []byte) *models.Usage {
	usage, _ := readingEvidence(body, true)
	if usage != nil && !holdsMedia(body) {
		usage.Media = &models.MediaEvidence{}
	}
	return usage
}

// holdsMedia reports whether a generateContent body has a part with inline
// data or a file, the shapes Gemini answers with an image in. Quotes inside a
// JSON text are escaped, so a model that writes the word does not match.
func holdsMedia(body []byte) bool {
	for _, key := range []string{`"inlineData"`, `"inline_data"`, `"fileData"`, `"file_data"`} {
		if bytes.Contains(body, []byte(key)) {
			return true
		}
	}
	return false
}

// readingEvidence decodes one generateContent reading. terminal is whether
// generation had already closed before it; the reading closes it too when
// TerminalReading accepts its candidates or prompt feedback. The result
// reports whether generation is closed after this reading.
func readingEvidence(body []byte, terminal bool) (*models.Usage, bool) {
	var response struct {
		Candidates []struct {
			FinishReason string `json:"finishReason"`
		} `json:"candidates"`
		PromptFeedback *struct {
			BlockReason string `json:"blockReason"`
		} `json:"promptFeedback"`
		Usage *struct {
			Prompt     *int `json:"promptTokenCount"`
			Completion *int `json:"candidatesTokenCount"`
			Cached     int  `json:"cachedContentTokenCount"`
			Thoughts   int  `json:"thoughtsTokenCount"`
			Total      int  `json:"totalTokenCount"`
			ToolPrompt int  `json:"toolUsePromptTokenCount"`
		} `json:"usageMetadata"`
	}
	if json.Unmarshal(body, &response) != nil {
		return nil, terminal
	}
	reasons := make([]string, len(response.Candidates))
	for i, c := range response.Candidates {
		reasons[i] = c.FinishReason
	}
	block := ""
	if response.PromptFeedback != nil {
		block = response.PromptFeedback.BlockReason
	}
	terminal = terminal || TerminalReading(reasons, block)
	if response.Usage == nil {
		return nil, terminal
	}
	raw := response.Usage
	u := TokenUsage(raw.Prompt, raw.Completion, raw.Total, raw.Thoughts, raw.ToolPrompt, terminal)
	if u != nil && raw.Cached > 0 {
		u.PromptDetails.CachedTokens = raw.Cached
		u.MergeDetails()
	}
	return u, terminal
}

// UsageEvidence merges only dimensions actually reported in the retained
// window. An empty trailing usageMetadata cannot erase an earlier reading.
// A frame at or after the one that closed generation is terminal; one
// before it is interim and never proves omitted candidates.
func (s *StreamUsageScanner) UsageEvidence() *models.Usage {
	var usage *models.Usage
	terminal := false
	for _, line := range sseDataLines(s.tail) {
		var reading *models.Usage
		reading, terminal = readingEvidence(line, terminal)
		usage = models.MergeUsage(usage, reading)
	}
	if usage != nil && !s.media {
		usage.Media = &models.MediaEvidence{Stream: true}
	}
	return usage
}
