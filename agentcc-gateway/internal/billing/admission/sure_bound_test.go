package admission

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing/mediabound"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A cache write for 12 hours counts at twice the write price, whether the 12-hour
// price is known or not. Nothing else changes with it.
func TestAWriteForHalfADayCountsTwice(t *testing.T) {
	const in, out = 1e-6, 1e-5
	plain := models.PriceCard{Prompt: in, Completion: out}
	write, hour := plain, plain
	write.CacheWrite = 1.25e-6
	hour.CacheWrite, hour.CacheWrite1h = 1.25e-6, 2e-6
	row := mediabound.ModelRow{ID: "openai/gpt-4o", ContextLength: 128_000}
	for _, tc := range []struct {
		name string
		ttl  string // as JSON writes it, always as long as the others of its length
		hop  Hop
		rate float64 // of a prompt token
	}{
		{"30 minutes", `"30m"`, Hop{Cards: []models.PriceCard{write}}, 1.25e-6},
		{"1 hour", `"1h"`, Hop{Cards: []models.PriceCard{hour}}, 2e-6},
		{"1 hour, no such price", `"1h"`, Hop{Cards: []models.PriceCard{write}}, 1.25e-6},
		{"12 hours", `"12h"`, Hop{Cards: []models.PriceCard{write}}, 2.5e-6},
		{"12 hours, an escaped 1", `"\u00312h"`, Hop{Cards: []models.PriceCard{write}}, 2.5e-6},
		{"12 hours, an escaped 2", `"1\u0032h"`, Hop{Cards: []models.PriceCard{write}}, 2.5e-6},
		{"12 hours, an escaped h", `"12\u0068"`, Hop{Cards: []models.PriceCard{write}}, 2.5e-6},
		{"12 hours, no write price", `"12h"`, Hop{Cards: []models.PriceCard{plain}}, in},
	} {
		for _, place := range []string{"a field", "a part", "a mark beside a message", "a mark on a tool"} {
			if strings.HasPrefix(place, "a mark") && tc.ttl != `"1h"` {
				continue // Claude's marks: https://platform.claude.com/docs/en/build-with-claude/prompt-caching
			}
			req := &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
			switch place {
			case "a field":
				req.Extra = map[string]json.RawMessage{"prompt_cache_options": json.RawMessage(`{"ttl":` + tc.ttl + `}`)}
			case "a part":
				req.Messages[0].Content = json.RawMessage(`[{"type":"text","text":"hi","prompt_cache_breakpoint":{"ttl":` + tc.ttl + `}}]`)
			case "a mark beside a message":
				req.Messages[0].CacheMarks = []models.CacheMark{{End: true, TTL: "1h"}}
			default:
				req.Tools = []models.Tool{{Type: "function", CacheMark: &models.CacheMark{TTL: "1h"}}}
			}
			bound := func(hop Hop, output int) int64 {
				hop.Row, hop.Context = row, row.ContextLength
				cost, _, ok := SureBound(req, hop)
				if !ok {
					t.Fatal("no bound")
				}
				return cost(output)
			}
			prompt := bound(Hop{Cards: []models.PriceCard{plain}}, 0) // $1 per million: its tokens
			want := float64(prompt)*tc.rate*1e6 + 100_000*out*1e6
			if got := float64(bound(tc.hop, 100_000)); got < want-0.01 || got > want+1 {
				t.Errorf("%s in %s: %g micros for %d tokens, want %g", tc.name, place, got, prompt, want)
			}
			rc := &models.RequestContext{Request: req}
			rc.Billing.ReservePrice = &tc.hop.Cards[0]
			credits := CreditBound(rc, "openai", row, nil, 0)(Estimate{Priced: true}, 100_000)
			if got := float64(credits.Micros); got < want-0.01 || got > want+1 {
				t.Errorf("%s in %s, on credits: %g micros, want %g", tc.name, place, got, want)
			}
		}
	}
}

// SureBound counts every answer, the dearest rates, the markup, and a price that
// the card does not show.
func TestSureBoundCountsTheDearestCall(t *testing.T) {
	three := 3
	req := func(n *int) *models.ChatCompletionRequest {
		return &models.ChatCompletionRequest{N: n, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	}
	base := models.PriceCard{Prompt: 1e-6, Completion: 1e-5}
	written := base
	written.CacheWrite = 2e-6
	double := func(in, out int) (float64, bool) { return 2 * (float64(in)*1e-6 + float64(out)*1e-5), true }
	row := mediabound.ModelRow{ID: "openai/gpt-4o", ContextLength: 128_000}
	bound := func(req *models.ChatCompletionRequest, hop Hop, output int) int64 {
		hop.Row, hop.Context = row, row.ContextLength
		cost, _, ok := SureBound(req, hop)
		if !ok {
			t.Fatal("no bound")
		}
		return cost(output)
	}
	prompt := bound(req(nil), Hop{Cards: []models.PriceCard{base}}, 0) // $1 per million: its tokens
	if prompt < 500 || prompt > 1000 {
		t.Fatalf("the prompt counts %d tokens, want the 512 of a template and a few", prompt)
	}
	for _, tc := range []struct {
		name string
		n    *int
		hop  Hop
		want int64
	}{
		{"one answer", nil, Hop{Cards: []models.PriceCard{base}}, prompt + 1000},
		{"three answers", &three, Hop{Cards: []models.PriceCard{base}}, bound(req(&three), Hop{Cards: []models.PriceCard{base}}, 0) + 3000},
		{"the dearest endpoint", nil, Hop{Cards: []models.PriceCard{base, written}}, 2*prompt + 1000},
		{"a markup", nil, Hop{Cards: []models.PriceCard{base}, MarkupBps: 10_000}, 2 * (prompt + 1000)},
		{"a price that the card does not show", nil, Hop{Cards: []models.PriceCard{base}, Tiered: double}, 2 * (prompt + 1000)},
		{"the same, with a cache write", nil, Hop{Cards: []models.PriceCard{written}, Tiered: double}, 4 * (prompt + 1000)},
	} {
		if got := bound(req(tc.n), tc.hop, 100); got != tc.want {
			t.Errorf("%s: %d, want %d", tc.name, got, tc.want)
		}
	}
}
