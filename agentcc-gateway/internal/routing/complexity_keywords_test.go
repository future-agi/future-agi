package routing

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Words that people use for a hard question raise its keyword score; an
// ordinary question keeps the score of one without such words.
func TestHardQuestionWordsRaiseTheKeywordScore(t *testing.T) {
	score := func(text string) int {
		content, err := json.Marshal(text)
		if err != nil {
			t.Fatal(err)
		}
		return scoreKeywords([]models.Message{{Role: "user", Content: content}})
	}
	for _, text := range []string{
		"This is a hard question about topology.",
		"A difficult case: who is liable here?",
		"Debug this deadlock.",
		"Architect a service for a million users.",
	} {
		if got := score(text); got == 0 {
			t.Errorf("score(%q) = 0, want more", text)
		}
	}
	if got := score("What is the capital of France?"); got != 0 {
		t.Errorf("an ordinary question scores %d, want 0", got)
	}
}
