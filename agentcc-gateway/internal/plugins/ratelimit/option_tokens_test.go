package ratelimit

import (
	"context"
	"encoding/json"
	"fmt"
	"math/rand"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
)

// A picture or speech request counts the same tokens with the messages of its view and
// without them.
func TestTokensOfAMediaRequestNeedNoMessages(t *testing.T) {
	p := New(config.RateLimitConfig{Enabled: true}, nil, NewRateLimiter())
	defer p.limiter.Stop()
	random := rand.New(rand.NewSource(7))
	texts := []string{"", "low", "1024x1536", "say it", "こんにちは、元気ですか", "a\n\"b\" <c>", strings.Repeat("word ", 90), strings.Repeat("QUJD", 300)}
	names := []string{"instructions", "negative_prompt", "x", "a name of words", "id", "notes"}
	var value func(depth int) any
	value = func(depth int) any {
		switch kind := random.Intn(6); {
		case kind == 0 && depth > 0:
			list := make([]any, random.Intn(4))
			for i := range list {
				list[i] = value(depth - 1)
			}
			return list
		case kind == 1 && depth > 0:
			object := map[string]any{}
			for range random.Intn(4) {
				object[names[random.Intn(len(names))]] = value(depth - 1)
			}
			return object
		case kind == 2:
			return random.Intn(100)
		default:
			return texts[random.Intn(len(texts))]
		}
	}
	counted := map[int64]bool{}
	for range 500 {
		options := models.MediaOptions{}
		for range random.Intn(5) {
			options[names[random.Intn(len(names))]], _ = json.Marshal(value(3))
		}
		said := texts[random.Intn(len(texts))]
		for name, view := range map[string]func() *requestview.Fields{
			"speech": func() *requestview.Fields {
				return requestview.Speech(&models.SpeechRequest{Input: said, Options: options})
			},
			"picture": func() *requestview.Fields {
				return requestview.Image(&models.ImageRequest{Prompt: said, Options: options})
			},
		} {
			made := view()
			made.ChatRequest(context.Background())
			with := p.estimateTokens(context.Background(), &models.RequestContext{PassThrough: made}, nil)
			without := p.estimateTokens(context.Background(), &models.RequestContext{PassThrough: view()}, nil)
			if with != without {
				t.Fatalf("%s: %d tokens with messages, %d without: %q %s", name, with, without, said, fmt.Sprint(options))
			}
			counted[with] = true
		}
	}
	if len(counted) < 50 {
		t.Errorf("only %d different counts", len(counted))
	}
}
