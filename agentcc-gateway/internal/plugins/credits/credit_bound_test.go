package credits

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const aFile = `[{"type":"text","text":"Read this."},{"type":"file","file":{"file_data":"https://a.test/one-page.pdf"}}]`

// todaysHold is the estimate that budgets and the spend guard use, at limit.
func todaysHold(g *managedGateway, rc *models.RequestContext, limit int) int64 {
	return admission.WorstCase(rc, rc.Provider, rc.Request.Model, g.plugin.prices, 500, limit).Micros
}

func pricedAt(card models.PriceCard) models.PriceLookup {
	return func(string, string, string) (models.PriceCard, bool) { return card, true }
}

func (g *managedGateway) admit(t *testing.T, rc *models.RequestContext) {
	t.Helper()
	if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatal(res.Error)
	}
}

// costOf is what the tokens cost at the prices per million, with the 5% markup.
func costOf(prompt int, promptPrice float64, output int, outputPrice float64) int64 {
	return int64((float64(prompt)*promptPrice + float64(output)*outputPrice) * 1.05)
}

// The hold covers a call whose prompt is as dense, and priced as high, as it can be.
func TestCreditHoldCoversTheDearestCall(t *testing.T) {
	const out = 1_000
	card := models.PriceCard{Prompt: 3e-6, Completion: 15e-6}
	with := func(edit func(*models.PriceCard)) models.PriceCard { c := card; edit(&c); return c }
	image := func(n int) string {
		return "[" + strings.TrimSuffix(strings.Repeat(`{"type":"image_url","image_url":{"url":"https://a.test/a.png"}},`, n), ",") + "]"
	}
	for _, tc := range []struct {
		name, model, content string
		card                 models.PriceCard
		endpoints            []models.PriceCard
		edit                 func(*models.ChatCompletionRequest)
		least                int64
	}{
		{name: "one token for each digit", content: `"` + strings.Repeat("7 ", 20_000) + `"`, card: card, least: costOf(40_000, 3, out, 15)},
		{name: "a tokenizer with a longer normal form", content: `"` + strings.Repeat("가", 1_000) + `"`, card: card, least: costOf(9_000, 3, out, 15)},
		{name: "a cache write", content: `"` + strings.Repeat("7 ", 20_000) + `"`,
			card: with(func(c *models.PriceCard) { c.CacheWrite = 3.75e-6 }), least: costOf(40_000, 3.75, out, 15)},
		{name: "a cache write for one hour", content: `[{"type":"text","text":"` + strings.Repeat("7 ", 20_000) + `","cache_control":{"type":"ephemeral","ttl":"1h"}}]`,
			card: with(func(c *models.PriceCard) { c.CacheWrite, c.CacheWrite1h = 3.75e-6, 6e-6 }), least: costOf(40_000, 6, out, 15)},
		{name: "a cache write for one hour, written with escapes", content: `[{"type":"text","text":"` + strings.Repeat("7 ", 20_000) + `","cache_control":{"type":"ephemeral","ttl":"\u0031\u0068"}}]`,
			card: with(func(c *models.PriceCard) { c.CacheWrite, c.CacheWrite1h = 3.75e-6, 6e-6 }), least: costOf(40_000, 6, out, 15)},
		{name: "a dearer price for the tokens of an image", model: "openai/gpt-5.5", content: image(3),
			card: with(func(c *models.PriceCard) { c.ImageToken = 8e-6 }), least: costOf(36_003, 8, out, 15)},
		{name: "a fee for each request", content: `"` + strings.Repeat("7 ", 20_000) + `"`,
			card: with(func(c *models.PriceCard) { c.Request = 0.5 }), least: 525_000 + costOf(40_000, 3, out, 15)},
		{name: "the dearest endpoint", content: `"` + strings.Repeat("7 ", 20_000) + `"`, card: card,
			endpoints: []models.PriceCard{card, with(func(c *models.PriceCard) { c.Prompt = 9e-6 }), card}, least: costOf(40_000, 9, out, 15)},
		{name: "tool definitions", content: `"hi"`, card: card, edit: func(r *models.ChatCompletionRequest) {
			r.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f", Description: strings.Repeat("7 ", 3_000)}}}
		}, least: costOf(6_000+1_024, 3, out, 15)},
		{name: "an answer format", content: `"hi"`, card: card, edit: func(r *models.ChatCompletionRequest) {
			r.ResponseFormat = &models.ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(`{"name":"a","description":"` + strings.Repeat("7 ", 3_000) + `"}`)}
		}, least: costOf(6_000+1_024, 3, out, 15)},
		{name: "dearer reasoning", content: `"hi"`, card: with(func(c *models.PriceCard) { c.Reasoning = 40e-6 }), least: costOf(1, 3, out, 40)},
		{name: "two answers", content: `"hi"`, card: card, edit: func(r *models.ChatCompletionRequest) { n := 2; r.N = &n }, least: costOf(1, 3, 2*out, 15)},
		{name: "an image", model: "openai/gpt-4o-mini", content: image(1), card: card, least: costOf(48_169, 3, out, 15)},
		{name: "each image", model: "openai/gpt-5.5", content: image(3), card: card, least: costOf(36_003, 3, out, 15)},
		{name: "an image without a published size", model: "someone/new", content: image(1), card: card, least: costOf(73_801, 3, out, 15)},
		{name: "a file", content: aFile, card: card, least: costOf(228_400, 3, out, 15)},
		{name: "a PDF as an image", content: `[{"type":"image_url","image_url":{"url":"data:application/pdf;base64,AAAA"}}]`, card: card, least: costOf(228_400, 3, out, 15)},
		{name: "audio", content: `[{"type":"input_audio","input_audio":{"data":"AAAA","format":"wav"}}]`,
			card: with(func(c *models.PriceCard) { c.Audio = 10e-6 }), least: costOf(228_400, 10, out, 15)},
		{name: "a video as a file", content: `[{"type":"file","file":{"file_data":"data:video/mp4;base64,AAAA"}}]`,
			card: with(func(c *models.PriceCard) { c.Audio = 10e-6 }), least: costOf(228_400, 10, out, 15)},
		{name: "a video page as an image", content: `[{"type":"image_url","image_url":{"url":"https://www.youtube.com/watch?v=a"}}]`,
			card: with(func(c *models.PriceCard) { c.Audio = 10e-6 }), least: costOf(228_400, 10, out, 15)},
		{name: "an earlier spoken answer", content: `"hi"`, card: card,
			edit: func(r *models.ChatCompletionRequest) { r.Messages[0].Audio = &models.MessageAudio{ID: "a"} }, least: costOf(228_400, 3, out, 15)},
		{name: "a long prompt's price step", content: `"` + strings.Repeat("7 ", 60_000) + `"`,
			card: with(func(c *models.PriceCard) {
				c.Steps = &models.PriceSteps{List: []models.PriceStep{{MinPromptTokens: 100_000, Card: models.PriceCard{Prompt: 6e-6, Completion: 30e-6}}}}
			}), least: costOf(120_000, 6, out, 30)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newManagedGateway(t, 100_000_000)
			g.plugin.SetPrices(pricedAt(tc.card))
			rc := managedRequest("req-1", out)
			defer rc.Release()
			if tc.model != "" {
				rc.Request.Model = tc.model
			}
			rc.Request.Messages[0].Content = json.RawMessage(tc.content)
			for _, card := range tc.endpoints {
				rc.Billing.EndpointSet = append(rc.Billing.EndpointSet, models.EndpointRef{Price: card})
			}
			if tc.edit != nil {
				tc.edit(rc.Request)
			}
			g.admit(t, rc)
			if held := g.account(t).HeldMicros; held < tc.least || held > tc.least+tc.least/2+20_000 {
				t.Errorf("held %d; the call can cost %d", held, tc.least)
			}
		})
	}
}

// A provider refuses a prompt above its context, so no hold counts more.
func TestCreditHoldStopsAtTheContext(t *testing.T) {
	g := newManagedGateway(t, 100_000_000)
	g.plugin.SetContextLength(func(string, string) int { return 128_000 })
	rc := managedRequest("req-1", 1_000)
	defer rc.Release()
	rc.Request.Messages[0].Content = json.RawMessage(aFile)
	g.admit(t, rc)
	if held, want := g.account(t).HeldMicros, costOf(128_000, 3, 1_000, 15); held != want {
		t.Errorf("held %d, want %d", held, want)
	}
}

// Without a limit from the caller or the gateway a call can use the model's maximum.
func TestCreditHoldWithoutALimitCoversTheModelsMaximum(t *testing.T) {
	g := newManagedGateway(t, 100_000_000)
	s := DefaultSettings()
	s.MarkupPercent, s.DefaultMaxOutputTokens = 5, 0
	g.plugin.SetSettings(s)
	g.plugin.SetMaxOutput(func(string, string) int { return 64_000 })
	rc := chatWithoutLimit("req-1")
	defer rc.Release()
	g.admit(t, rc)
	if held, least := g.account(t).HeldMicros, costOf(1, 3, 64_000, 15); held < least || rc.Billing.OutputLimit != 0 {
		t.Errorf("held %d for limit %d, want at least %d without a limit", held, rc.Billing.OutputLimit, least)
	}
}

// What a hold covers beyond the estimate is never charged to a call that broke
// without a reported cost: a one-page PDF costs what it did.
func TestBrokenCallIsNotChargedForALargerHold(t *testing.T) {
	broken := func(rc *models.RequestContext, provider string) {
		rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: provider, Model: rc.Request.Model,
			CredentialType: models.CredentialManaged, Outcome: models.OutcomeError, DispatchedWithoutUsage: true,
			Pricing: models.NewAttemptPricing(&rc.Billing)})
	}
	for _, rig := range orgLedgerRigs(t) {
		for _, tc := range []struct {
			name  string
			limit int
			hop   bool
		}{{"the caller's limit", 1_000, false}, {"no limit", 0, false}, {"a fallback hop", 1_000, true}} {
			t.Run(rig.name+"/"+tc.name, func(t *testing.T) {
				g := newManagedGateway(t, 0)
				org := testOrg + tc.name
				rig.ledger.SetMicros(org, 100_000_000)
				g.plugin.SetOrgLedger(rig.ledger, true)
				rc := chatWithoutLimit("req-" + tc.name)
				defer rc.Release()
				rc.Metadata["org_id"] = org
				if tc.limit > 0 {
					rc.Request.MaxTokens = &tc.limit
				}
				rc.Request.Messages[0].Content = json.RawMessage(aFile)
				today := todaysHold(g, rc, 4_096)
				g.admit(t, rc)
				broken(rc, rc.Provider)
				want := today
				if tc.hop {
					if ok, err := g.plugin.ReserveAdd(rc, rc.Provider, rc.Request.Model); !ok || err != nil {
						t.Fatal(ok, err)
					}
					broken(rc, rc.Provider)
					want += today
				}
				if rc.Billing.HoldMicros < 2*today {
					t.Fatalf("held %d, not more than before (%d)", rc.Billing.HoldMicros, today)
				}
				g.plugin.ProcessResponse(context.Background(), rc)
				if a, err := rig.ledger.Account(context.Background(), org); err != nil || a.SpentMicros != want || a.HeldMicros != 0 {
					t.Errorf("account %+v, %v; want %d spent", a, err, want)
				}
			})
		}
	}
}

// A call whose bound does not fit runs on the hold it had before when no other
// such call runs, and only a balance below that is refused, for that amount.
func TestBoundThatDoesNotFitRefusesNoCall(t *testing.T) {
	var logs strings.Builder
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&logs, nil)))
	defer slog.SetDefault(previous)
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			logs.Reset()
			g := newManagedGateway(t, 0)
			g.plugin.SetOrgLedger(rig.ledger, true)
			call := func(id string) (*models.RequestContext, *models.APIError) {
				rc := managedRequest(id, 1_000)
				t.Cleanup(rc.Release)
				rc.Request.Messages[0].Content = json.RawMessage(aFile)
				return rc, g.plugin.ProcessRequest(context.Background(), rc).Error
			}
			probe := managedRequest("probe", 1_000)
			defer probe.Release()
			probe.Request.Messages[0].Content = json.RawMessage(aFile)
			today := todaysHold(g, probe, 0)

			rig.ledger.SetMicros(testOrg, 2*today)
			for i := range 2 {
				rc, refused := call(fmt.Sprintf("req-%d", i))
				if refused != nil || rc.Billing.HoldMicros != today || rc.Billing.AttemptHoldMicros != today {
					t.Fatalf("call %d: %v, held %d; want %d", i, refused, rc.Billing.HoldMicros, today)
				}
				if i == 0 {
					rc.RunFinalizers()
				}
			}
			rig.ledger.SetMicros(testOrg, today-1)
			_, refused := call("req-refused")
			if refused == nil || refused.Status != 402 {
				t.Fatalf("a call above the balance: %v, want 402", refused)
			}
			if _, body := writeBody(t, refused); body["required_usd"] != float64(today)/1e6 {
				t.Errorf("the refusal names %v, want %d micros", body["required_usd"], today)
			}
			if n := strings.Count(logs.String(), "does not cover the most this call can cost"); n != 2 ||
				!strings.Contains(logs.String(), fmt.Sprintf(`"free_micros":%d`, 2*today)) {
				t.Errorf("%d log lines, want one for each call that ran: %s", n, &logs)
			}
		})
	}
}

// Calls at the same time take the bound while it fits. One more runs on its
// estimate, and the others are told to try again.
func TestParallelCallsWithBounds(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			g := newManagedGateway(t, 0)
			g.plugin.SetOrgLedger(rig.ledger, true)
			rig.ledger.SetMicros(testOrg, 2_000_000)
			const calls = 40
			held, refusals, today := make(chan int64, calls), make(chan *models.APIError, calls), int64(0)
			for i := range calls {
				rc := managedRequest(fmt.Sprintf("req-%d", i), 1_000)
				t.Cleanup(rc.Release)
				rc.Request.Messages[0].Content = json.RawMessage(aFile)
				today = todaysHold(g, rc, 0)
				go func() {
					if refused := g.plugin.ProcessRequest(context.Background(), rc).Error; refused != nil {
						refusals <- refused
						held <- 0
						return
					}
					held <- rc.Billing.HoldMicros
				}()
			}
			var sum int64
			bounds, estimates := 0, 0
			for range calls {
				switch h := <-held; {
				case h == today:
					estimates++
					sum += h
				case h > 0:
					bounds++
					sum += h
				}
			}
			a, err := rig.ledger.Account(context.Background(), testOrg)
			if err != nil || a.HeldMicros != sum || a.AvailableMicros() < 0 {
				t.Errorf("account %+v, %v; the calls hold %d", a, err, sum)
			}
			if bounds != 2 || estimates != 1 {
				t.Errorf("%d calls at the bound, %d at the estimate; want 2 and 1", bounds, estimates)
			}
			close(refusals)
			for refused := range refusals {
				if _, meta := writeBody(t, refused); meta["code"] != codeCreditsInsufficient || meta["limit_source"] != models.LimitSourceInFlight {
					t.Errorf("a call was refused with %v, want the in-flight 402", meta)
				}
			}
		})
	}
}

// Only the running attempt holds its bound. So at every balance a request gets
// the hops, and the output limits, that it got when each attempt held its estimate.
func TestHopsRunAsBesideEstimates(t *testing.T) {
	const model, most = "test-model", 64_000
	contents := map[string]string{
		"text":  `"` + strings.Repeat("7 ", 6_000) + `"`,
		"image": `[{"type":"text","text":"What is this?"},{"type":"image_url","image_url":{"url":"https://a.test/cat.png"}}]`,
	}
	call := func(g *managedGateway, id, content string, callersLimit int) *models.RequestContext {
		rc := chatWithoutLimit(id)
		rc.Request.Messages[0].Content = json.RawMessage(content)
		if callersLimit > 0 {
			rc.Request.MaxTokens = &callersLimit
		}
		return rc
	}
	for _, rig := range orgLedgerRigs(t) {
		for _, tc := range []struct {
			content      string
			callersLimit int
		}{{"text", 0}, {"text", 1_000}, {"image", 0}, {"image", 1_000}} {
			content, callersLimit := contents[tc.content], tc.callersLimit
			t.Run(fmt.Sprintf("%s/%s/%d", rig.name, tc.content, callersLimit), func(t *testing.T) {
				g := newManagedGateway(t, 0)
				g.plugin.SetOrgLedger(rig.ledger, true)
				g.plugin.SetMaxOutput(func(string, string) int { return most })
				probe := call(g, "probe", content, callersLimit)
				defer probe.Release()
				estimate := func(limit int) int64 { return todaysHold(g, probe, limit) }
				// before is the limit of the next attempt when balance is free, as
				// it was with estimates alone; -1 when it is refused.
				before := func(balance int64) int {
					if callersLimit == 0 {
						for _, limit := range []int{most, 16_384} {
							if estimate(limit) <= balance/4 {
								return limit
							}
						}
					}
					if estimate(4_096) > balance {
						return -1
					}
					if callersLimit > 0 {
						return 0 // the gateway sends none of its own
					}
					return 4_096
				}
				least := estimate(4_096)
				var balances []int64
				for balance := least; balance < 100*least; balance += balance / 30 {
					balances = append(balances, balance)
				}
				for _, limit := range []int{4_096, 16_384, most} {
					for attempts := range int64(3) {
						exactly := (attempts + 1) * estimate(limit)
						balances = append(balances, exactly-1, exactly, exactly+1)
					}
				}
				raised := 0
				for i, balance := range balances {
					id := fmt.Sprintf("%s-%s-%d-%d", rig.name, tc.content, callersLimit, i)
					rig.ledger.SetMicros(testOrg+id, balance)
					rc := call(g, id, content, callersLimit)
					rc.Metadata["org_id"] = testOrg + id
					free := balance
					var estimates int64
					for hop := range 3 {
						want, ran := before(free), false
						if hop == 0 {
							ran = g.plugin.ProcessRequest(context.Background(), rc).Error == nil
						} else {
							ok, err := g.plugin.ReserveAdd(rc, rc.Provider, model)
							if err != nil {
								t.Fatal(err)
							}
							ran, rc.Billing.LastAddPending = ok, false // it is sent
						}
						if ran != (want >= 0) || (ran && rc.Billing.OutputLimit != want) {
							t.Fatalf("balance %d, attempt %d: ran %v with limit %d, before %d", balance, hop, ran, rc.Billing.OutputLimit, want)
						}
						if !ran {
							break
						}
						held := estimate(want)
						free, estimates = free-held, estimates+held
						a, err := rig.ledger.Account(context.Background(), testOrg+id)
						if err != nil || a.HeldMicros != rc.Billing.HoldMicros || a.HeldMicros > balance ||
							a.HeldMicros != estimates+rc.Billing.HoldExcessMicros || rc.Billing.HoldExcessMicros < rc.Billing.AttemptHoldMicros-held {
							t.Fatalf("balance %d, attempt %d: account %+v, %v; request holds %d, %d above the estimates (%d)",
								balance, hop, a, err, rc.Billing.HoldMicros, rc.Billing.HoldExcessMicros, estimates)
						}
						if hop > 0 && rc.Billing.AttemptHoldMicros > held {
							raised++
						}
					}
					g.plugin.Void(rc, "test")
					if a, _ := rig.ledger.Account(context.Background(), testOrg+id); a.HeldMicros != 0 {
						t.Fatalf("balance %d: %d stay held", balance, a.HeldMicros)
					}
					rc.Release()
				}
				if raised == 0 {
					t.Error("no hop held its bound")
				}
			})
		}
	}
}

// A cheap hop after a dear one needs no new hold when the dear one's excess
// covers it. What is left of the excess serves the hop after that.
func TestExcessOfADearAttemptServesTheNextOnes(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			g := newManagedGateway(t, 0)
			rig.ledger.SetMicros(testOrg, 100_000_000)
			g.plugin.SetOrgLedger(rig.ledger, true)
			rc := managedRequest("req-excess", 1_000)
			defer rc.Release()
			rc.Request.Messages[0].Content = json.RawMessage(aFile)
			g.admit(t, rc)
			first, estimate := rc.Billing.HoldMicros, todaysHold(g, rc, 0)
			rc.Request.Messages[0].Content = json.RawMessage(`"hi"`)
			var cheap int64
			for range 2 {
				if ok, err := g.plugin.ReserveAdd(rc, rc.Provider, rc.Request.Model); !ok || err != nil {
					t.Fatal(ok, err)
				}
				rc.Billing.LastAddPending = false // it is sent
				cheap += todaysHold(g, rc, 0)
			}
			a, err := rig.ledger.Account(context.Background(), testOrg)
			if err != nil || a.HeldMicros != first || rc.Billing.HoldMicros != first || rc.Billing.HoldExcessMicros != first-estimate-cheap {
				t.Errorf("account %+v, %v; request %d, excess %d; want %d held", a, err, rc.Billing.HoldMicros, rc.Billing.HoldExcessMicros, first)
			}
		})
	}
}

// While an attempt runs, the hold is the charge of every ended attempt and the
// most of the running one. An ended attempt that reported usage can be charged
// more than its estimate, so it keeps its whole hold. A hop that was held and not
// sent leaves no hold.
func TestAttemptWithUsageKeepsItsWholeHold(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			g := newManagedGateway(t, 0)
			g.plugin.SetOrgLedger(rig.ledger, true)
			// run is a call whose first attempt reported usage, then failed.
			run := func(name string, balance int64, usage bool) (rc *models.RequestContext, first, estimate int64, ran bool) {
				rc = managedRequest("req-"+name, 1_000)
				t.Cleanup(rc.Release)
				rc.Metadata["org_id"] = testOrg + name
				rig.ledger.SetMicros(testOrg+name, balance)
				rc.Request.Messages[0].Content = json.RawMessage(aFile)
				g.admit(t, rc)
				first, estimate = rc.Billing.HoldMicros, todaysHold(g, rc, 0)
				a := models.Attempt{Kind: models.AttemptPrimary, Provider: rc.Provider, Model: rc.Request.Model,
					CredentialType: models.CredentialManaged, Outcome: models.OutcomeError}
				if usage {
					prompt, answer := 220_000, 900
					a.PromptTokens, a.CompletionTokens, a.Usage = prompt, answer, models.NewUsage(&prompt, &answer)
				}
				rc.AddAttempt(a)
				ran, err := g.plugin.ReserveAdd(rc, rc.Provider, rc.Request.Model)
				if err != nil {
					t.Fatal(err)
				}
				return rc, first, estimate, ran
			}
			rc, most, estimate, ran := run("large", 100_000_000, true)
			if !ran || rc.Billing.HoldMicros != 2*most {
				t.Errorf("ran %v, held %d, want two times %d", ran, rc.Billing.HoldMicros, most)
			}
			if ran, err := g.plugin.ReserveAdd(rc, rc.Provider, rc.Request.Model); !ran || err != nil || rc.Billing.HoldMicros != 2*most {
				t.Errorf("after an attempt that was held and not sent: ran %v, %v, held %d, want %d", ran, err, rc.Billing.HoldMicros, 2*most)
			}
			if rc, _, _, ran := run("none", 100_000_000, false); !ran || rc.Billing.HoldMicros != most+estimate {
				t.Errorf("without usage: ran %v, held %d, want %d", ran, rc.Billing.HoldMicros, most+estimate)
			}

			rc, _, _, ran = run("exact", most+estimate, true)
			if !ran || rc.Billing.HoldMicros != most+estimate {
				t.Fatalf("a balance for the two: ran %v, held %d, want %d", ran, rc.Billing.HoldMicros, most+estimate)
			}
			usage := costOf(220_000, 3, 900, 15)
			if usage <= estimate || usage > most {
				t.Fatalf("the usage costs %d, want it between %d and %d", usage, estimate, most)
			}
			rc.Billing.BilledMicros = usage + estimate
			g.plugin.ProcessResponse(context.Background(), rc)
			if a, err := rig.ledger.Account(context.Background(), testOrg+"exact"); err != nil || a.AvailableMicros() < 0 || a.SpentMicros != usage+estimate {
				t.Errorf("account %+v, %v; want %d spent and nothing below zero", a, err, usage+estimate)
			}

			rc, _, _, ran = run("short", most+estimate-1, true)
			if ran || rc.Billing.HoldMicros != most {
				t.Errorf("one micro too little: ran %v, held %d, want only %d", ran, rc.Billing.HoldMicros, most)
			}
			rc.Billing.BilledMicros = usage
			g.plugin.ProcessResponse(context.Background(), rc)
			if a, err := rig.ledger.Account(context.Background(), testOrg+"short"); err != nil || a.AvailableMicros() < 0 || a.SpentMicros != usage {
				t.Errorf("account %+v, %v; want %d spent and nothing below zero", a, err, usage)
			}
		})
	}
}

// A hop that was held and not sent leaves the next hop's hold as it is without that
// hop: nothing of it stays, and nothing of an earlier attempt's hold is used for it.
func TestSkippedHopLeavesTheNextHold(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		for _, usage := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/usage=%v", rig.name, usage), func(t *testing.T) {
				g := newManagedGateway(t, 0)
				g.plugin.SetOrgLedger(rig.ledger, true)
				// run is a call whose first attempt failed, then its hops: skip ends
				// each one but the last.
				run := func(name string, hops int, skip func(*models.RequestContext)) (held, first int64) {
					org := fmt.Sprintf("%s-%s-%v", testOrg, name, usage)
					rc := managedRequest("req-"+name, 1_000)
					t.Cleanup(rc.Release)
					rc.Metadata["org_id"] = org
					rig.ledger.SetMicros(org, 100_000_000)
					rc.Request.Messages[0].Content = json.RawMessage(aFile)
					g.admit(t, rc)
					first = rc.Billing.HoldMicros
					a := models.Attempt{Kind: models.AttemptPrimary, Provider: rc.Provider, Model: rc.Request.Model,
						CredentialType: models.CredentialManaged, Outcome: models.OutcomeError}
					if usage {
						prompt, answer := 220_000, 900
						a.PromptTokens, a.CompletionTokens, a.Usage = prompt, answer, models.NewUsage(&prompt, &answer)
					}
					rc.AddAttempt(a)
					for i := range hops {
						if i > 0 {
							skip(rc)
						}
						if ran, err := g.plugin.ReserveAdd(rc, rc.Provider, rc.Request.Model); !ran || err != nil {
							t.Fatalf("%s, hop %d: ran %v, %v", name, i, ran, err)
						}
					}
					acct, err := rig.ledger.Account(context.Background(), org)
					if err != nil || acct.HeldMicros != rc.Billing.HoldMicros {
						t.Errorf("%s: the ledger holds %d, the request %d, %v", name, acct.HeldMicros, rc.Billing.HoldMicros, err)
					}
					return rc.Billing.HoldMicros, first
				}
				want, first := run("one", 1, nil)
				if usage && want != 2*first {
					t.Fatalf("held %d with one hop, want two times %d", want, first)
				}
				for name, skip := range map[string]func(*models.RequestContext){
					"given-back": g.plugin.ReleaseLastAdd,
					"left":       func(*models.RequestContext) {},
					"own-key": func(rc *models.RequestContext) {
						rc.Metadata["billing_mode"] = models.BillingModeBYOK
						ran, err := g.plugin.ReserveAdd(rc, "operator", "gpt-4o")
						if !ran || err != nil || rc.Billing.HoldMicros != first {
							t.Errorf("own-key hop: ran %v, %v, held %d, want %d", ran, err, rc.Billing.HoldMicros, first)
						}
						rc.Metadata["billing_mode"] = models.BillingModeManaged
					},
				} {
					if got, _ := run(name, 3, skip); got != want {
						t.Errorf("%s: held %d after two skipped hops, want %d as without them", name, got, want)
					}
				}
			})
		}
	}
}

// The ledger of an owned request charges its whole hold for a call without an
// answer, so that hold stays the estimate.
func TestOwnedRequestIsNotHeldAtTheBound(t *testing.T) {
	g := newManagedGateway(t, 100_000_000)
	rc := managedRequest("req-1", 1_000)
	defer rc.Release()
	rc.Billing.OwnedRequired = true
	rc.Request.Messages[0].Content = json.RawMessage(aFile)
	today := todaysHold(g, rc, 0)
	g.admit(t, rc)
	if rc.Billing.HoldMicros != today {
		t.Errorf("held %d, want %d", rc.Billing.HoldMicros, today)
	}
}

// An answer above the limit it was sent with is logged. It is charged in full.
func TestAnswerAboveItsLimitIsLogged(t *testing.T) {
	for _, tc := range []struct {
		name           string
		answer, copies int
		limit          int
		logged         bool
	}{
		{"above", 1_020, 1, 1_000, true}, {"one percent", 1_010, 1, 1_000, false}, {"two answers", 1_900, 2, 1_000, false},
		{"the gateway's limit", 70_000, 1, 0, true}, {"below the gateway's limit", 60_000, 1, 0, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var logs strings.Builder
			previous := slog.Default()
			slog.SetDefault(slog.New(slog.NewJSONHandler(&logs, nil)))
			defer slog.SetDefault(previous)
			g := newManagedGateway(t, 100_000_000)
			rc := chatWithoutLimit("req-1")
			defer rc.Release()
			rc.Request.N = &tc.copies
			if tc.limit > 0 {
				rc.Request.MaxTokens = &tc.limit
			}
			g.admit(t, rc)
			prompt := 10
			rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: rc.Provider, Model: rc.Request.Model,
				CredentialType: models.CredentialManaged, Outcome: models.OutcomeSuccess, Usage: models.NewUsage(&prompt, &tc.answer)})
			rc.Billing.BilledMicros = 5_000
			g.plugin.ProcessResponse(context.Background(), rc)
			if got := strings.Contains(logs.String(), "above its output limit"); got != tc.logged {
				t.Errorf("logged %v, want %v: %s", got, tc.logged, &logs)
			}
		})
	}
}

// A prepaid key's hold is its own estimate: the bound causes no 402 there.
func TestPrepaidKeyHoldIgnoresTheBound(t *testing.T) {
	g := newManagedGateway(t, 100_000_000)
	rc := managedRequest("req-1", 1_000)
	defer rc.Release()
	rc.Request.Messages[0].Content = json.RawMessage(aFile)
	before := g.plugin.estimateKeyHoldMicros(rc)
	g.admit(t, rc)
	after, want := g.plugin.estimateKeyHoldMicros(rc), todaysHold(g, rc, 0)
	if before != want || after != want {
		t.Errorf("the key's hold is %d, then %d; want %d", before, after, want)
	}
}

// The holds of one request, with a retry and a fallback, read its content in a
// time that grows with the length: twice the length takes about twice as long.
// The limit has much room, for a busy machine. Files are 10 MB. Kinds that take
// seconds for each MB under the race detector are smaller.
func TestTimeOfTheHoldsGrowsWithTheLength(t *testing.T) {
	fill := func(unit string, size int) string { return strings.Repeat(unit, size/len(unit)) }
	file := func(fields string) string { return `[{"type":"file","file":{` + fields + `}}]` }
	const large, small = 10 << 20, 512 << 10
	for _, tc := range []struct {
		name    string
		size    int
		content func(size int) string
	}{
		{"a PDF", large, func(n int) string { return file(`"file_data":"JVBERi` + fill("L1R5cGUvUGFnZXM", n) + `"`) }},
		{"a long name after the data", small, func(n int) string { return file(`"file_data":"JVBERi","filename":"` + fill(`\"type\":`, n) + `"`) }},
		{"a long name before the data", small, func(n int) string { return file(`"filename":"` + fill(`\"file_data\":`, n) + `","file_data":"JVBERi"`) }},
		{"base64 with errors", large, func(n int) string {
			return file(`"file_data":"data:application/pdf;base64,JVBERi` + fill("A=*", n) + `"`)
		}},
		{"a data URL without its data", large, func(n int) string { return file(`"file_data":"data:` + fill("text/plain;", n) + `"`) }},
		{"an image_url without its data", large, func(n int) string { return `[{"type":"image_url","image_url":{"url":"data:` + fill("a;", n) + `"}}]` }},
		{"a text file", large, func(n int) string { return file(`"file_data":"data:text/plain,` + fill("7 ", n) + `"`) }},
		{"many small files", small, func(n int) string {
			return "[" + strings.TrimSuffix(fill(`{"type":"file","file":{"file_data":"https://a.test/a.pdf"}},`, n), ",") + "]"
		}},
		{"text with quotes", small, func(n int) string { return `"` + fill(`\"1`, n) + `"` }},
		{"text with accents", small, func(n int) string { return `"` + fill("가e\u0301", n) + `"` }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newManagedGateway(t, 1<<50)
			took := func(size int) time.Duration {
				rc := managedRequest(fmt.Sprintf("req-%d-%d", size, time.Now().UnixNano()), 1_000)
				defer rc.Release()
				rc.Request.Messages[0].Content = json.RawMessage(tc.content(size))
				begin := time.Now()
				g.admit(t, rc)
				for range 2 {
					if ok, err := g.plugin.ReserveAdd(rc, rc.Provider, rc.Request.Model); !ok || err != nil {
						t.Fatal(ok, err)
					}
				}
				return time.Since(begin)
			}
			var half, whole time.Duration
			for range 3 { // a pause of the machine is not a finding
				half, whole = took(tc.size/2), took(tc.size)
				if whole <= 3*half+2*time.Second {
					t.Logf("half: %v, whole: %v", half, whole)
					return
				}
			}
			t.Errorf("half of %d bytes takes %v, all of them %v", tc.size, half, whole)
		})
	}
}
