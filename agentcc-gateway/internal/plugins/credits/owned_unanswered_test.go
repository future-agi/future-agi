package credits

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/inclusive"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// sentHop is one managed attempt that is sent and whose usage never comes.
type sentHop struct {
	model  string
	pinned *models.PriceCard
	set    []models.EndpointRef
}

// normalTextPrice is what a hop is charged without usage: the estimate at the
// base text prices alone, whatever its hold is.
func (h sentHop) normalTextPrice(t *testing.T, req *models.ChatCompletionRequest) int64 {
	t.Helper()
	if h.pinned != nil && h.pinned.Inclusive != nil {
		q := h.pinned.Inclusive
		r := *req
		r.Model = h.model
		micros, err := inclusive.Bound(&r, &models.InclusivePrice{Contract: q.Contract, Model: q.Model, Prompt: q.Prompt, Completion: q.Completion,
			CacheRead: q.CacheRead, CacheWrite: q.CacheWrite, Reasoning: q.Reasoning, Image: q.Image, Generation: q.Generation,
			RouterUniverse: q.RouterUniverse, SnapshotModels: q.SnapshotModels, ContextLimit: q.ContextLimit, OutputLimit: q.OutputLimit})
		if err != nil {
			t.Fatal(err)
		}
		return micros
	}
	cards := []models.PriceCard{}
	for _, ref := range h.set {
		cards = append(cards, ref.Price)
	}
	if len(cards) == 0 {
		cards = append(cards, *h.pinned)
	}
	most := int64(0)
	for _, c := range cards {
		text := models.PriceCard{Prompt: c.Prompt, Completion: c.Completion, Request: c.Request}
		most = max(most, billing.EstimateWorstCaseMicros(req, text, 500, 4096))
	}
	return most
}

// sendWithoutUsage sends the hops and returns the hold, the charge, and, when
// the gateway owns its attempts, the charge of the recovery after a crash that
// left only what was written before the last hop was sent.
func sendWithoutUsage(t *testing.T, req models.ChatCompletionRequest, owned bool, usage *models.Usage, hops ...sentHop) (held, charged, recovered int64) {
	t.Helper()
	g := newManagedGateway(t, 1<<45)
	pricing := costplugin.New(true, func() *modeldb.ModelDB { return nil }, nil, nil)
	pricing.SetManagedMarkup(5)
	rc := managedRequest("req-sent", 1000)
	defer rc.Release()
	rc.Request = &req
	rc.Billing.OwnedRequired = owned
	for i, h := range hops {
		rc.Request.Model = h.model
		rc.Billing.ReservePrice, rc.Billing.EndpointSet = h.pinned, h.set
		if i == 0 {
			if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatalf("%s: %v", h.model, res.Error)
			}
		} else if ok, err := g.plugin.ReserveAdd(rc, rc.Provider, h.model); err != nil || !ok {
			t.Fatalf("%s: second hold %t, %v", h.model, ok, err)
		}
		id := rc.Billing.OwnedAttemptID
		if owned {
			if err := g.plugin.BeginInclusive(rc, id); err != nil {
				t.Fatal(err)
			}
		}
		if owned && i == len(hops)-1 {
			journal, err := g.mem.ReadOwnedJournal(context.Background(), testOrg, rc.RequestID)
			if err != nil {
				t.Fatal(err)
			}
			recovered = journal.RecoveryRecord(testOrg, rc.RequestID, time.Now()).BilledMicros
		}
		rc.AddAttempt(models.Attempt{FinancialID: id, Provider: rc.Provider, Model: h.model, CredentialType: models.CredentialManaged,
			Outcome: models.OutcomeTimeout, DispatchedWithoutUsage: true, Usage: usage, UsageEstimated: usage != nil, Pricing: models.NewAttemptPricing(&rc.Billing)})
	}
	held = g.account(t).HeldMicros
	pricing.ProcessResponse(context.Background(), rc)
	g.plugin.ProcessResponse(context.Background(), rc)
	a := g.account(t)
	if a.HeldMicros != 0 {
		t.Errorf("%s: %d still held", hops[0].model, a.HeldMicros)
	}
	return held, a.SpentMicros, recovered
}

// A gateway with cat2 owns every managed attempt. An attempt that it sent and
// got no usage for is charged at the normal text price, not at a hold raised
// for a price that may not have applied: at once, and after a crash.
func TestOwnedCallWithoutUsageIsChargedAtTheNormalTextPrice(t *testing.T) {
	dear := models.PriceCard{Prompt: 5e-6, Completion: 9e-6}
	token := func(id string, step models.PriceStep) sentHop {
		step.Card = dear
		return sentHop{model: id, pinned: &models.PriceCard{Prompt: 1e-6, Completion: 2e-6, Source: models.PriceSourceCatalog,
			Steps: &models.PriceSteps{List: []models.PriceStep{step}}}}
	}
	peak := token("acme/peak", models.PriceStep{UTCStart: 100, UTCEnd: 1500})
	long := token("acme/long", models.PriceStep{MinPromptTokens: 2000}) // reached by the bytes of the prompt, not by its tokens
	image := sentHop{model: "acme/image", pinned: &models.PriceCard{Source: models.PriceSourceCatalog, Inclusive: &models.InclusivePrice{Contract: catalog.InclusiveFamilyContract,
		Model: "acme/image", Prompt: "0.000001", Completion: "0.000002", CacheRead: "0", CacheWrite: "0", Reasoning: "0", Image: "0.000001",
		ImageOutRate: "0.00006", StepFrom: 2000, StepInput: "0.000002", StepOutput: "0.00006", ContextLimit: 65536, OutputLimit: 32768}}}
	out := 1000
	req := models.ChatCompletionRequest{MaxTokens: &out, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"` + strings.Repeat("word ", 1000) + `"`)}}}
	cut := &models.Usage{PromptTokens: 1200, CompletionTokens: 20, TotalTokens: 1220, Estimated: true}
	for _, tc := range []struct {
		name  string
		usage *models.Usage
		hops  []sentHop
	}{
		{"time of day", nil, []sentHop{peak}},
		{"long prompt price", nil, []sentHop{long}},
		{"image output", nil, []sentHop{image}},
		{"cut stream", cut, []sentHop{peak}},
		{"cut stream, image output", cut, []sentHop{image}},
		{"fallback", nil, []sentHop{peak, long}},
		{"fallback to image output", nil, []sentHop{long, image}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			want := int64(0)
			for _, h := range tc.hops {
				want += h.normalTextPrice(t, &req)
			}
			held, charged, recovered := sendWithoutUsage(t, req, true, tc.usage, tc.hops...)
			if held <= want || charged != want || recovered != want {
				t.Errorf("held %d, charged %d, after a crash %d, want a charge of %d", held, charged, recovered, want)
			}
		})
	}
}

// The same for every managed model, with and without cat2, so that no later
// change of a hold moves this charge.
func TestEveryManagedModelWithoutUsageIsChargedAtTheNormalTextPrice(t *testing.T) {
	const listed = "../../catalog/testdata/price_lines.json"
	list, err := os.ReadFile(listed)
	if err != nil {
		t.Fatal(err)
	}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/models" {
			http.NotFound(w, r)
			return
		}
		_, _ = w.Write(list)
	}))
	defer upstream.Close()
	now := time.Date(2026, 11, 3, 0, 0, 0, 0, time.UTC)
	out := 1000
	for _, refreshed := range []bool{false, true} {
		words := 2000 // the bundled list has no long-prompt price
		if refreshed {
			words = 60000
		}
		prompts := map[string]json.RawMessage{"short": json.RawMessage(`"hello"`), "long": json.RawMessage(`"` + strings.Repeat("word ", words) + `"`)}
		for _, cat2 := range []bool{false, true} {
			t.Run(fmt.Sprintf("refreshed=%t/cat2=%t", refreshed, cat2), func(t *testing.T) {
				source := []catalog.Source{{ProviderID: "openrouter", Type: catalog.SourceOpenRouter, URL: upstream.URL + "/api/v1/models"}}
				store := catalog.NewStore()
				if err := store.Configure(catalog.Options{CAT2Enabled: &cat2, Now: func() time.Time { return now }}); err != nil {
					t.Fatal(err)
				}
				catalog.Seed(store, source)
				if refreshed {
					catalog.NewRefresher(context.Background(), store, source, nil).RefreshModels("openrouter")
				}
				cat := store.Load()
				ids := []string{}
				for id, m := range cat.Snapshots()[0].Models {
					if cat.ServesManaged("openrouter", id) && m.Servable(now) {
						ids = append(ids, id)
					}
				}
				sort.Strings(ids)
				sold, raised := 0, 0
				for i, id := range ids {
					if raceEnabled && !refreshed && i%10 != 0 {
						continue
					}
					m, _ := cat.Get("openrouter", id)
					card, ok := cat.PriceCard("openrouter", id, "")
					if !ok {
						t.Fatalf("%s has no price", id)
					}
					for size, content := range prompts {
						req := models.ChatCompletionRequest{Model: id, MaxTokens: &out, Messages: []models.Message{{Role: "user", Content: content}}}
						v := eligibility.Check(&eligibility.Input{Model: id, ProviderID: "openrouter", Managed: true, Aggregator: true, Entry: m, Request: &req, Now: now,
							Host: "openrouter", Org: &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}})
						if !v.OK {
							continue // the prompt does not fit the model
						}
						v.Price = &card
						hop := sentHop{model: id, pinned: &card, set: holdEndpointRefs(v, cat.ID())}
						want := hop.normalTextPrice(t, &req)
						held, charged, recovered := sendWithoutUsage(t, req, cat2, nil, hop)
						if held < want || charged != want || cat2 && recovered != want {
							t.Errorf("%s, %s prompt: held %d, charged %d, after a crash %d, want a charge of %d", id, size, held, charged, recovered, want)
						}
						sold++
						if held > want {
							raised++
						}
					}
				}
				t.Logf("%d calls, %d with a raised hold", sold, raised)
				if sold == 0 || refreshed && raised == 0 {
					t.Errorf("%d calls, %d with a raised hold", sold, raised)
				}
			})
		}
	}
}
