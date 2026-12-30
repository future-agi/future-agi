package openai

import (
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// thinksOutsideOutput reports whether the upstream is Google's OpenAI-compatible API, of
// Gemini or of Vertex AI: it leaves thinking tokens, which it bills as output, out of
// completion_tokens and counts them in total_tokens.
func (p *Provider) thinksOutsideOutput() bool {
	switch strings.ToLower(strings.TrimSpace(p.configType)) {
	case "google", "gemini", "vertex", "vertex_ai":
		return true
	}
	host := p.baseURLHost
	return host == "generativelanguage.googleapis.com" || host == "aiplatform.googleapis.com" ||
		strings.HasSuffix(host, "-aiplatform.googleapis.com") ||
		(strings.HasPrefix(host, "aiplatform.") && strings.HasSuffix(host, ".rep.googleapis.com"))
}

// streamedThinking counts the thinking tokens of a stream's usage reports as output.
type streamedThinking struct {
	answers  int          // how many the request asked for
	finished map[int]bool // the answers that have ended, by index
}

func newStreamedThinking(req *models.ChatCompletionRequest) *streamedThinking {
	s := &streamedThinking{answers: 1, finished: map[int]bool{}}
	if req.N != nil {
		s.answers = max(1, *req.N)
	}
	return s
}

func (s *streamedThinking) count(chunk *models.StreamChunk) {
	for _, c := range chunk.Choices {
		if c.FinishReason != nil && *c.FinishReason != "" {
			s.finished[c.Index] = true
		}
	}
	chunk.Usage.CountThinkingAsOutput(len(s.finished) >= s.answers)
}
