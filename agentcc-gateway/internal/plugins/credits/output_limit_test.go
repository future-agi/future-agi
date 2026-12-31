package credits

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// chatWithoutLimit is managedRequest with no max_tokens, for a model with a
// known maximum above every default.
func chatWithoutLimit(id string) *models.RequestContext {
	rc := managedRequest(id, 0)
	rc.Request.MaxTokens = nil
	rc.Billing.EndpointMaxOutput = 128_000
	return rc
}

func TestOutputLimitsStayInsideTheModelTheEndpointsAndTheContext(t *testing.T) {
	long := json.RawMessage(`"` + strings.Repeat("abcd", 30_000) + `"`) // about 30,000 tokens
	margin := billing.EstimateInputTokens(&models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: long}}}) * 3 / 2
	for _, tc := range []struct {
		name  string
		setup func(p *Plugin, rc *models.RequestContext)
		want  []int
	}{
		{"a large maximum", func(*Plugin, *models.RequestContext) {}, []int{65_536, 16_384, 4_096}},
		{"no known maximum", func(_ *Plugin, rc *models.RequestContext) { rc.Billing.EndpointMaxOutput = 0 }, []int{4_096}},
		{"no known maximum and a smaller org estimate", func(p *Plugin, rc *models.RequestContext) {
			rc.Billing.EndpointMaxOutput = 0
			p.SetOrgMaxTokens(func(string) int { return 2_000 })
		}, []int{2_000}},
		{"no known maximum and a larger org estimate", func(p *Plugin, rc *models.RequestContext) {
			rc.Billing.EndpointMaxOutput = 0
			p.SetOrgMaxTokens(func(string) int { return 100_000 })
		}, []int{4_096}},
		{"listed as free", func(_ *Plugin, rc *models.RequestContext) {
			rc.Billing.ReservePrice = &models.PriceCard{ExplicitFree: true}
		}, nil},
		{"listed as free, found by lookup", func(p *Plugin, _ *models.RequestContext) {
			p.SetPrices(func(string, string, string) (models.PriceCard, bool) {
				return models.PriceCard{ExplicitFree: true}, true
			})
		}, nil},
		{"no price that is known", func(_ *Plugin, rc *models.RequestContext) {
			rc.Billing.ReservePrice = &models.PriceCard{UnknownPrice: true}
		}, []int{65_536, 16_384, 4_096}},
		{"no token price, but not free", func(_ *Plugin, rc *models.RequestContext) {
			rc.Billing.ReservePrice = &models.PriceCard{CacheRead: 1e-6}
		}, []int{65_536, 16_384, 4_096}},
		{"the model's maximum", func(p *Plugin, _ *models.RequestContext) {
			p.SetMaxOutput(func(string, string) int { return 32_000 })
		}, []int{32_000, 16_384, 4_096}},
		{"a small maximum has one step", func(p *Plugin, _ *models.RequestContext) {
			p.SetMaxOutput(func(string, string) int { return 2_000 })
		}, []int{2_000}},
		{"the lowest endpoint maximum", func(_ *Plugin, rc *models.RequestContext) { rc.Billing.EndpointMaxOutput = 7_168 }, []int{7_168, 4_096}},
		{"the context left by the prompt", func(_ *Plugin, rc *models.RequestContext) {
			rc.Billing.EndpointContext = 100_000
			rc.Request.Messages[0].Content = long
		}, []int{100_000 - margin, 16_384, 4_096}},
		{"the context decides over the org's estimate", func(p *Plugin, rc *models.RequestContext) {
			rc.Billing.EndpointContext = 100_000
			rc.Request.Messages[0].Content = long
			p.SetOrgMaxTokens(func(string) int { return 60_000 })
		}, []int{100_000 - margin}},
		{"too little room for the org's estimate", func(p *Plugin, rc *models.RequestContext) {
			rc.Billing.EndpointContext = margin + 10_000
			rc.Request.Messages[0].Content = long
			p.SetOrgMaxTokens(func(string) int { return 12_000 })
		}, nil},
		{"a small maximum fits", func(_ *Plugin, rc *models.RequestContext) {
			rc.Billing.EndpointContext, rc.Billing.EndpointMaxOutput = margin+8_000, 8_000
			rc.Request.Messages[0].Content = long
		}, []int{8_000, 4_096}},
		{"a small maximum does not fit", func(_ *Plugin, rc *models.RequestContext) {
			rc.Billing.EndpointContext, rc.Billing.EndpointMaxOutput = margin+7_999, 8_000
			rc.Request.Messages[0].Content = long
		}, []int{0, 4_096}},
		{"the catalog's context without endpoints", func(p *Plugin, _ *models.RequestContext) {
			p.SetContextLength(func(string, string) int { return 20_015 })
		}, []int{20_000, 16_384, 4_096}},
		{"no room: no limit", func(_ *Plugin, rc *models.RequestContext) {
			rc.Billing.EndpointContext = margin + 4_095
			rc.Request.Messages[0].Content = long
		}, nil},
		{"the org's estimate alone", func(p *Plugin, _ *models.RequestContext) {
			p.SetOrgMaxTokens(func(string) int { return 100_000 })
		}, []int{100_000}},
		{"thinking above the smallest", func(_ *Plugin, rc *models.RequestContext) {
			rc.Request.Extra = map[string]json.RawMessage{"reasoning": json.RawMessage(`{"max_tokens":20000}`)}
		}, []int{65_536, 0}},
		{"thinking above all", func(_ *Plugin, rc *models.RequestContext) {
			rc.Request.Extra = map[string]json.RawMessage{"reasoning": json.RawMessage(`{"max_tokens":65536}`)}
		}, nil},
		{"reasoning effort is no number", func(_ *Plugin, rc *models.RequestContext) {
			rc.Request.Extra = map[string]json.RawMessage{"reasoning": json.RawMessage(`{"effort":"high"}`)}
		}, []int{65_536, 16_384, 4_096}},
		{"the caller's max_tokens", func(_ *Plugin, rc *models.RequestContext) { n := 9; rc.Request.MaxTokens = &n }, nil},
		{"the caller's max_completion_tokens", func(_ *Plugin, rc *models.RequestContext) { n := 9; rc.Request.MaxCompletionTokens = &n }, nil},
		{"switched off", func(p *Plugin, _ *models.RequestContext) {
			s := DefaultSettings()
			s.DefaultMaxOutputTokens = 0
			p.SetSettings(s)
		}, nil},
		{"an operator's lower default", func(p *Plugin, _ *models.RequestContext) {
			s := DefaultSettings()
			s.DefaultMaxOutputTokens = 2_000
			p.SetSettings(s)
		}, []int{2_000}},
		{"an owned request", func(_ *Plugin, rc *models.RequestContext) { rc.Billing.OwnedRequired = true }, []int{65_536, 16_384, 4_096}},
		{"an inclusive request", func(_ *Plugin, rc *models.RequestContext) {
			rc.Billing.ReservePrice = &models.PriceCard{Inclusive: &models.InclusivePrice{Model: "m"}}
		}, nil},
		{"a document beside the text", func(_ *Plugin, rc *models.RequestContext) {
			rc.Request.Messages[0].Content = json.RawMessage(`[{"type":"text","text":"hi"},{"type":"file","file":{"file_id":"f"}}]`)
		}, []int{16_384, 4_096}},
		{"a document and a small maximum", func(_ *Plugin, rc *models.RequestContext) {
			rc.Billing.EndpointMaxOutput = 8_000
			rc.Request.Messages[0].Content = json.RawMessage(`[{"type":"file","file":{"file_id":"f"}}]`)
		}, []int{8_000, 4_096}},
		{"a document and a thinking budget that needs more", func(_ *Plugin, rc *models.RequestContext) {
			rc.Request.Messages[0].Content = json.RawMessage(`[{"type":"file","file":{"file_id":"f"}}]`)
			rc.Request.Extra = map[string]json.RawMessage{"reasoning": json.RawMessage(`{"max_tokens":16384}`)}
		}, []int{65_536, 0}},
		{"no known maximum and a thinking budget", func(_ *Plugin, rc *models.RequestContext) {
			rc.Billing.EndpointMaxOutput = 0
			rc.Request.Extra = map[string]json.RawMessage{"reasoning": json.RawMessage(`{"max_tokens":4096}`)}
		}, nil},
		{"no chat request", func(_ *Plugin, rc *models.RequestContext) { rc.Request = nil }, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newManagedGateway(t, 0)
			rc := chatWithoutLimit("req-1")
			defer rc.Release()
			tc.setup(g.plugin, rc)
			got, room, _ := g.plugin.outputLimits(rc, rc.Provider, "m")
			for i := range got {
				if got[i] > room {
					got[i] = 0 // allowed by the balance, but not sent
				}
			}
			if fmt.Sprint(got) != fmt.Sprint(tc.want) {
				t.Fatalf("limits = %v, want %v", got, tc.want)
			}
		})
	}
}

// The context is shared out by the count of the text that is sent: JSON with
// numbers takes more tokens than prose of the same size, so it leaves less room.
func TestTheRoomForALimitFollowsTheTextOfThePrompt(t *testing.T) {
	const size, window, most = 200_000, 131_072, 65_536
	prose := strings.Repeat("some plain words about the weather ", size/35)
	proseTokens := billing.EstimateInputTokens(&models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: jsonText(t, prose)}}})
	for _, tc := range []struct {
		name, text string
		want       []int
	}{
		{"prose", prose, []int{window - proseTokens*3/2, 16_384, 4_096}},
		{"JSON with numbers", strings.Repeat(`{"id":48213,"price":19.75,"stock":307},`, size/39), nil},
		{"hexadecimal digits", strings.Repeat("9f3a07c4e1b85d26", size/16), nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newManagedGateway(t, 0)
			rc := chatWithoutLimit("req-1")
			defer rc.Release()
			rc.Billing.EndpointContext, rc.Billing.EndpointMaxOutput = window, most
			rc.Request.Messages[0].Content = jsonText(t, tc.text)
			got, _, _ := g.plugin.outputLimits(rc, rc.Provider, "m")
			if fmt.Sprint(got) != fmt.Sprint(tc.want) {
				t.Fatalf("limits = %v, want %v", got, tc.want)
			}
		})
	}
}

func jsonText(t *testing.T, text string) json.RawMessage {
	t.Helper()
	raw, err := json.Marshal(text)
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

// drainedLedger takes the org's free credit away between the balance read and
// the hold, as another replica's call may.
type drainedLedger struct {
	*billing.MemoryLedger
	take int64
	fail error
}

func (l *drainedLedger) Account(ctx context.Context, org string) (billing.Account, error) {
	if l.fail != nil {
		return billing.Account{}, l.fail
	}
	a, err := l.MemoryLedger.Account(ctx, org)
	if l.take > 0 {
		if _, e := l.Reserve(ctx, org, "another-call", l.take, 1<<40, billing.ReserveNew); e != nil {
			return a, e
		}
		l.take = 0
	}
	return a, err
}

func TestOutputLimitStepsDownWhenTheBalanceShrinksMeanwhile(t *testing.T) {
	g := newManagedGateway(t, 5_000_000)
	g.plugin.SetOrgLedger(NewOrgLedger(&drainedLedger{MemoryLedger: g.mem, take: 4_700_000}), true)
	rc := chatWithoutLimit("req-1")
	defer rc.Release()
	if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatal(res.Error)
	}
	// 65,536 tokens hold $1.03, more than the $0.30 left; 16,384 hold $0.26.
	if rc.Billing.OutputLimit != 16_384 {
		t.Fatalf("limit %d; want 16384", rc.Billing.OutputLimit)
	}
	if rc.Billing.HoldMicros != rc.Billing.AttemptHoldMicros {
		t.Fatalf("held %d for an attempt of %d: a refused step took a hold", rc.Billing.HoldMicros, rc.Billing.AttemptHoldMicros)
	}
}

func TestUnreadableBalanceRefusesTheCall(t *testing.T) {
	g := newManagedGateway(t, 5_000_000)
	g.plugin.SetOrgLedger(NewOrgLedger(&drainedLedger{MemoryLedger: g.mem, fail: errors.New("store down")}), true)
	rc := chatWithoutLimit("req-1")
	defer rc.Release()
	res := g.plugin.ProcessRequest(context.Background(), rc)
	if res.Error == nil || res.Error.Status != 503 || rc.Billing.Reserved {
		t.Fatalf("error %v, reserved %v; want 503 and no hold", res.Error, rc.Billing.Reserved)
	}
}

// On the memory ledger and on Redis: the hold is for the limit that is sent,
// and an attempt with no answer settles below it, at the smallest hold. An
// owned request, whose ledger takes only its whole hold for such an attempt,
// gets no limit from the gateway (TestOutputLimitsStayInside…).
func TestUnansweredAttemptSettlesBelowItsHoldOnBothLedgers(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			rig.ledger.SetMicros(testOrg, 100_000_000)
			p := newManagedGateway(t, 0).plugin
			p.SetOrgLedger(rig.ledger, true)
			rc := chatWithoutLimit("req-1")
			defer rc.Release()
			if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatal(res.Error)
			}
			held, charge := rc.Billing.HoldMicros, models.NewAttemptPricing(&rc.Billing).WithoutUsage()
			if rc.Billing.OutputLimit != 65_536 || charge <= 0 || charge >= held {
				t.Fatalf("limit %d, hold %d, charge without an answer %d", rc.Billing.OutputLimit, held, charge)
			}
			rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: "openrouter", Model: rc.Request.Model,
				CredentialType: models.CredentialManaged, Outcome: models.OutcomeError, DispatchedWithoutUsage: true,
				Pricing: models.NewAttemptPricing(&rc.Billing)})
			p.ProcessResponse(context.Background(), rc)
			out := rig.outbox(t, testOrg)
			if len(out) != 1 || out[0]["kind"] != "spend" || out[0]["billed_micros"] != fmt.Sprint(charge) || out[0]["hold_micros"] != fmt.Sprint(held) {
				t.Fatalf("outbox = %v, want one spend of %d on a hold of %d", out, charge, held)
			}
			acct, err := rig.ledger.Account(context.Background(), testOrg)
			if err != nil || acct.HeldMicros != 0 || acct.SpentMicros != charge {
				t.Fatalf("account %+v, %v; want nothing held and %d spent", acct, err, charge)
			}
		})
	}
}

// A model without a known maximum is named in the log once per process.
func TestModelWithoutAKnownMaximumIsLoggedOnce(t *testing.T) {
	var logs strings.Builder
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&logs, nil)))
	defer slog.SetDefault(previous)
	g := newManagedGateway(t, 100_000_000)
	for i := range 3 {
		rc := chatWithoutLimit(fmt.Sprintf("req-%d", i))
		rc.Billing.EndpointMaxOutput = 0
		if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
			t.Fatal(res.Error)
		}
		if rc.Billing.OutputLimit != 4_096 {
			t.Errorf("limit %d, want 4096", rc.Billing.OutputLimit)
		}
		rc.Release()
	}
	if n := strings.Count(logs.String(), "no known maximum output"); n != 1 || !strings.Contains(logs.String(), `"model":"anthropic/claude-sonnet-5.5"`) {
		t.Errorf("%d log lines, want 1 with the model: %s", n, &logs)
	}
}

// A price step that the prompt can reach and the gateway's larger limit both
// raise the hold. Neither raises the charge of a call with no answer: it is
// what the same call costs at the base prices with the smallest limit. The case
// with the caller's limit is a guard: the gateway sets no limit there.
func TestUnansweredCallPaysNeitherForAStepNorForTheLargerLimit(t *testing.T) {
	base := models.PriceCard{Prompt: 1e-6, Completion: 2e-6, Source: models.PriceSourceCatalog}
	stepped := base
	stepped.Steps = &models.PriceSteps{List: []models.PriceStep{{MinPromptTokens: 1000, Card: models.PriceCard{Prompt: 5e-6, Completion: 9e-6}}}}

	// send holds hops attempts one after the other and leaves each without an answer.
	send := func(t *testing.T, card models.PriceCard, limit, maxTokens, hops int) (held, spent int64, sent int) {
		t.Helper()
		g := newManagedGateway(t, 100_000_000)
		s := DefaultSettings()
		s.DefaultMaxOutputTokens = limit
		g.plugin.SetSettings(s)
		rc := chatWithoutLimit("req-both")
		defer rc.Release()
		rc.Request.Messages[0].Content = json.RawMessage(`"` + strings.Repeat("word ", 1000) + `"`)
		if maxTokens > 0 {
			rc.Request.MaxTokens = &maxTokens
		}
		rc.Billing.EndpointSet = []models.EndpointRef{{Price: card}}
		if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
			t.Fatal(res.Error)
		}
		for hop := range hops {
			if hop > 0 {
				if ok, err := g.plugin.ReserveAdd(rc, rc.Provider, rc.Request.Model); err != nil || !ok {
					t.Fatalf("hold %d: %t, %v", hop+1, ok, err)
				}
			}
			rc.AddAttempt(models.Attempt{Provider: rc.Provider, Model: rc.Request.Model, CredentialType: models.CredentialManaged,
				Outcome: models.OutcomeTimeout, DispatchedWithoutUsage: true, Pricing: models.NewAttemptPricing(&rc.Billing)})
		}
		held, sent = g.account(t).HeldMicros, rc.Billing.OutputLimit
		g.plugin.ProcessResponse(context.Background(), rc)
		return held, g.account(t).SpentMicros, sent
	}
	for _, tc := range []struct {
		name                  string
		maxTokens, hops, sent int
	}{
		{"no limit of its own", 0, 1, 65_536},
		{"the caller's limit", 4_096, 1, 0},
		{"a fallback", 0, 2, 65_536},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, want, _ := send(t, base, 0, tc.maxTokens, tc.hops)
			low, _, _ := send(t, stepped, 0, tc.maxTokens, tc.hops)
			held, spent, sent := send(t, stepped, 65_536, tc.maxTokens, tc.hops)
			if sent != tc.sent || spent != want || want == 0 || low <= want {
				t.Errorf("sent %d, spent %d, want %d and %d", sent, spent, tc.sent, want)
			}
			// Without a limit the hold covers the model's maximum of 128,000 tokens.
			if tc.sent > 0 && held >= low || tc.sent == 0 && held != low {
				t.Errorf("held %d beside %d without a limit from the gateway", held, low)
			}
		})
	}
}

// The gateway's own limit is for a call that is paid from credits. A prepaid
// key on the org's own provider gets none, and its hold is at the own-key
// price; on a managed model it gets the limit and is held at the managed price.
func TestPrepaidKeyGetsTheGatewaysLimitOnlyOnCredits(t *testing.T) {
	own := models.PriceCard{Prompt: 1e-6, Completion: 2e-6, Source: models.PriceSourceModelDB}
	for _, tc := range []struct {
		name, mode string
		sent       int
		hold       int64 // 10 input and 4,096 output tokens, 5% markup
	}{
		{"own provider", models.BillingModeBYOK, 0, 8_613},
		{"credits", models.BillingModeManaged, 65_536, 64_544},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newManagedGateway(t, 100_000_000)
			keys := auth.NewKeyStore(config.AuthConfig{Keys: []config.AuthKeyConfig{{Name: "prepaid", Key: "sk-prepaid", KeyType: "managed", CreditBalance: 5}}})
			g.plugin.keyStore = keys
			g.plugin.SetOwnKeyPrices(func(string, string, string) (models.PriceCard, bool) { return own, true })
			rc := chatWithoutLimit("req-key")
			defer rc.Release()
			rc.Metadata["billing_mode"], rc.Metadata["key_type"] = tc.mode, "managed"
			rc.Metadata["auth_key_id"] = keys.List()[0].ID
			if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatal(res.Error)
			}
			if rc.Billing.OutputLimit != tc.sent || rc.Billing.KeyHoldMicros != tc.hold {
				t.Errorf("limit %d, key held %d, want %d and %d", rc.Billing.OutputLimit, rc.Billing.KeyHoldMicros, tc.sent, tc.hold)
			}
		})
	}
}

// With managed.catalogue_families enabled, every managed call is owned
// (OwnedRequired). A call without max_tokens still receives a gateway output
// limit and holds for that limit, while an unanswered call charges only the
// base unanswered estimate both immediately and on crash recovery.
func TestOwnedRequestWithoutMaxTokensGetsOutputLimitAndUnansweredCharge(t *testing.T) {
	g := newManagedGateway(t, 1<<40)
	rc := chatWithoutLimit("req-owned-limit")
	defer rc.Release()
	rc.Billing.OwnedRequired = true

	base := admission.WorstCase(rc, rc.Provider, rc.Request.Model, g.plugin.prices, g.plugin.settings.markupBps(), g.plugin.settings.ReserveDefaultOutputTokens)
	if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatalf("ProcessRequest: %v", res.Error)
	}
	if !rc.Billing.OwnedRequest {
		t.Fatal("OwnedRequest = false, want true")
	}
	if rc.Billing.OutputLimit != 65_536 {
		t.Fatalf("OutputLimit = %d, want 65536", rc.Billing.OutputLimit)
	}
	if rc.Billing.HoldMicros <= base.Micros {
		t.Fatalf("HoldMicros = %d, want > base %d", rc.Billing.HoldMicros, base.Micros)
	}
	id := rc.Billing.OwnedAttemptID
	if err := g.plugin.BeginInclusive(rc, id); err != nil {
		t.Fatalf("BeginInclusive: %v", err)
	}
	journal, err := g.mem.ReadOwnedJournal(context.Background(), testOrg, rc.RequestID)
	if err != nil {
		t.Fatalf("ReadOwnedJournal: %v", err)
	}
	recovered := journal.RecoveryRecord(testOrg, rc.RequestID, time.Now()).BilledMicros
	rc.AddAttempt(models.Attempt{
		FinancialID:            id,
		Provider:               rc.Provider,
		Model:                  rc.Request.Model,
		CredentialType:         models.CredentialManaged,
		Outcome:                models.OutcomeTimeout,
		DispatchedWithoutUsage: true,
		Pricing:                models.NewAttemptPricing(&rc.Billing),
	})
	g.plugin.ProcessResponse(context.Background(), rc)
	a := g.account(t)
	if a.HeldMicros != 0 {
		t.Errorf("HeldMicros = %d, want 0", a.HeldMicros)
	}
	if a.SpentMicros != base.Micros || recovered != base.Micros {
		t.Errorf("spent %d, recovered %d, want base unanswered %d (hold was %d)", a.SpentMicros, recovered, base.Micros, rc.Billing.HoldMicros)
	}
}
