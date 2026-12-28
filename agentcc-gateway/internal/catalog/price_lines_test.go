package catalog

import (
	"compress/gzip"
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"
)

// soldByMaker counts the credit-sold models of each maker among the ids both
// lists hold. Google's need the image family switched on.
func soldByMaker(list, other map[string]*Model) map[string]int {
	sold := map[string]int{}
	for id, m := range list {
		if other[id] == nil {
			continue
		}
		c := *m
		c.InclusiveEnabled = cat2FamilyMember(id)
		if c.ManagedBillable(SourceOpenRouter) {
			maker, _, _ := strings.Cut(strings.TrimPrefix(id, "~"), "/")
			sold[maker]++
		}
	}
	return sold
}

// price_lines.json holds one model for each shape of price OpenRouter lists.
func TestListedPriceFormsStaySold(t *testing.T) {
	listed, err := ParseOpenRouter(fixture(t, "price_lines.json"))
	if err != nil {
		t.Fatal(err)
	}
	bundled, _, err := BundledOpenRouter()
	if err != nil {
		t.Fatal(err)
	}
	before, now := soldByMaker(bundled, listed), soldByMaker(listed, bundled)
	for _, maker := range []string{"anthropic", "openai", "x-ai", "google"} {
		if before[maker] == 0 || now[maker] < before[maker] {
			t.Errorf("%s: %d models sold from the listed prices, %d from the bundled ones", maker, now[maker], before[maker])
		}
	}
	// A router's price depends on what it routes to; nothing else is left out.
	for id, m := range listed {
		m.InclusiveEnabled = cat2FamilyMember(id)
		if sold := m.ManagedBillable(SourceOpenRouter); sold != (id != "openrouter/auto") {
			t.Errorf("%s sold = %t", id, sold)
		}
	}
}

func TestUnknownPriceLine(t *testing.T) {
	for _, tc := range []struct {
		name, id, price string
		priced, sold    bool
		free            bool
	}{
		{"only charge is unknown", "acme/m:free", `{"prompt":"0","completion":"0","video":"0.01"}`, false, false, false},
		{"only charge is unreadable", "acme/m:free", `{"prompt":"0","completion":"0","video":{"second":"0.01"}}`, false, false, false},
		{"only charge is one hour cache", "acme/m:free", `{"prompt":"0","completion":"0","input_cache_write_1h":"0.01"}`, true, false, false},
		{"only a step charges", "acme/m:free", `{"prompt":"0","completion":"0","overrides":[{"min_prompt_tokens":10,"prompt":"0.01"}]}`, true, false, false},
		{"unknown line at zero", "acme/m:free", `{"prompt":"0","completion":"0","video":"0"}`, true, true, true},
		{"next to a price", "acme/m", `{"prompt":"0.000001","completion":"0.000002","video":"0.01"}`, true, true, false},
		{"next to a price on a free id", "acme/m:free", `{"prompt":"0","completion":"0.000002","video":"0.01"}`, true, true, false},
		{"negative", "acme/m", `{"prompt":"0.000001","completion":"0.000002","video":"-1"}`, false, false, false},
		{"known line missing", "acme/m", `{"prompt":"0.000001","video":"0.01"}`, false, false, false},
		{"known line unreadable", "acme/m", `{"prompt":"0.000001","completion":"0.000002","audio":"n/a"}`, false, false, false},
		{"step line unreadable", "acme/m", `{"prompt":"0.000001","completion":"0.000002","overrides":[{"min_prompt_tokens":10,"prompt":"n/a"}]}`, false, false, false},
		{"step size unreadable", "acme/m", `{"prompt":"0.000001","completion":"0.000002","overrides":[{"min_prompt_tokens":"ten","prompt":"1"}]}`, false, false, false},
		{"step hour unreadable", "acme/m", `{"prompt":"0.000001","completion":"0.000002","overrides":[{"utc_start":1290,"prompt":"1"}]}`, false, false, false},
		{"step day unreadable", "acme/m", `{"prompt":"0.000001","completion":"0.000002","overrides":[{"utc_days":["someday"],"prompt":"1"}]}`, false, false, false},
		{"step with an unknown condition", "acme/m", `{"prompt":"0.000001","completion":"0.000002","overrides":[{"region":"eu","prompt":"0.1"}]}`, true, true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			all, err := ParseOpenRouter([]byte(fmt.Sprintf(`{"data":[{"id":%q,"pricing":%s}]}`, tc.id, tc.price)))
			if err != nil {
				t.Fatal(err)
			}
			m := all[tc.id]
			if m.Priced() != tc.priced || m.ManagedBillable(SourceOpenRouter) != tc.sold || m.ExplicitlyFree(SourceOpenRouter) != tc.free {
				t.Errorf("model priced=%t sold=%t free=%t, want %t %t %t", m.Priced(), m.ManagedBillable(SourceOpenRouter),
					m.ExplicitlyFree(SourceOpenRouter), tc.priced, tc.sold, tc.free)
			}
			eps, err := ParseOpenRouterEndpoints(tc.id, []byte(fmt.Sprintf(`{"data":{"id":%q,"endpoints":[{"tag":"solo","pricing":%s}]}}`, tc.id, tc.price)))
			if err != nil || len(eps) != 1 {
				t.Fatalf("endpoints=%d err=%v", len(eps), err)
			}
			if got := eps[0].ManagedBillable(tc.id); got != tc.sold {
				t.Errorf("endpoint sold=%t, want %t", got, tc.sold)
			}
		})
	}
}

// A price line that only a step lists marks the paid model and leaves it sold.
func TestUnknownPriceLineInAStepOnly(t *testing.T) {
	all, err := ParseOpenRouter([]byte(`{"data":[{"id":"acme/m","pricing":{"prompt":"0.000001","completion":"0.000002",
		"overrides":[{"min_prompt_tokens":10,"prompt":"0.000002","video":"0.1"}]}}]}`))
	if err != nil {
		t.Fatal(err)
	}
	m := all["acme/m"]
	if !m.Prices.Card(m.PriceTiers).UnknownPrice || !m.ManagedBillable(SourceOpenRouter) {
		t.Errorf("unknown=%t sold=%t, want both", m.Prices.UnknownPrice, m.ManagedBillable(SourceOpenRouter))
	}
}

// The mark of a price that the gateway cannot read is on the model, its
// endpoint, their cards and the saved list, and none of them is free.
func TestUnknownPriceMarkOutlivesARestart(t *testing.T) {
	const line, step = `{"prompt":"0","completion":"0","video":"0.01"}`, `{"prompt":"0","completion":"0","overrides":[{"region":"eu","prompt":"0.01"}]}`
	for id, price := range map[string]string{"acme/line:free": line, "acme/step:free": step} {
		models, err := ParseOpenRouter([]byte(fmt.Sprintf(`{"data":[{"id":%q,"pricing":%s}]}`, id, price)))
		if err != nil {
			t.Fatal(err)
		}
		models[id].Endpoints, err = ParseOpenRouterEndpoints(id, []byte(fmt.Sprintf(`{"data":{"id":%q,"endpoints":[{"tag":"solo","pricing":%s}]}}`, id, price)))
		if err != nil || len(models[id].Endpoints) != 1 {
			t.Fatalf("endpoints=%d err=%v", len(models[id].Endpoints), err)
		}
		check := func(when string, cat *Catalog) {
			t.Helper()
			m, ok := cat.Get("openrouter", id)
			if !ok || len(m.Endpoints) != 1 {
				t.Fatalf("%s: %s is not in the list with its endpoint", when, id)
			}
			e := &m.Endpoints[0]
			if m.ExplicitlyFree(SourceOpenRouter) || m.ManagedBillable(SourceOpenRouter) || e.ManagedBillable(id) || cat.ServesManaged("openrouter", id) {
				t.Errorf("%s: %s is free or sold", when, id)
			}
			for name, p := range map[string]Prices{"model": m.Prices, "endpoint": e.Prices} {
				card := p.Card(nil)
				card.ExplicitFree = true
				if !p.UnknownPrice || !card.UnknownPrice || card.Billable() {
					t.Errorf("%s: the %s of %s lost the mark: %+v", when, name, id, p)
				}
			}
		}
		dir := t.TempDir()
		open := func() *Store {
			s := NewStore()
			if err := s.Configure(Options{SnapshotDir: dir, Providers: []string{"openrouter"}}); err != nil {
				t.Fatal(err)
			}
			return s
		}
		s := open()
		s.Put(&Snapshot{ProviderID: "openrouter", CatalogSource: SourceOpenRouter, Source: OriginLive, FetchedAt: time.Now(), Models: models})
		check("fresh", s.Load())
		check("after a restart", open().Load())
	}
}

// A refresh reads the model list only, so a model keeps its bundled endpoints.
// Those with the listed base price take the listed steps and lines. The others
// have their own prices, which the list does not show: they take them for the
// hold only.
func TestBundledEndpointsTakeTheListedSteps(t *testing.T) {
	list := func(step string) []byte {
		return []byte(`{"data":[
			{"id":"openai/gpt-5.4","pricing":{"prompt":"0.0000025","completion":"0.000015","video":"1",
				"overrides":[{"min_prompt_tokens":272000,"prompt":"` + step + `","completion":"0.0000225"}]}},
			{"id":"google/gemini-3.1-flash-image","pricing":{"prompt":"0.0000005","completion":"0.000003","image_output":"0.00006"}},
			{"id":"anthropic/claude-haiku-5.5","pricing":{"prompt":"0.0000001","completion":"0.0000005","input_cache_write_1h":"0.0000002"}},
			{"id":"qwen/qwen3-235b-a22b-2507","pricing":{"prompt":"0.00000022","completion":"0.00000088",
				"overrides":[{"min_prompt_tokens":272000,"prompt":"` + step + `"}]}}]}`)
	}
	u := newFakeUpstream(t, list("0.000004"))
	s, r, _ := newTestRefresher(t, u, newFakeClock(), Options{})
	Seed(s, []Source{u.source("or")})
	before := s.Load()
	r.RefreshModels("or")
	u.set(func(u *fakeUpstream) { u.models = list("0.000005") }) // the second list wins
	r.RefreshModels("or")
	// The last one has two bundled endpoints of one ID, each with its own price.
	for _, id := range []string{"openai/gpt-5.4", "google/gemini-3.1-flash-image", "anthropic/claude-haiku-5.5",
		"qwen/qwen3-235b-a22b-2507"} {
		old, _ := before.Get("or", id)
		m, _ := s.Load().Get("or", id)
		if len(old.Endpoints) == 0 || len(m.Endpoints) != len(old.Endpoints) {
			t.Fatalf("%s: %d endpoints after the refresh, %d before", id, len(m.Endpoints), len(old.Endpoints))
		}
		same, own := 0, 0
		for i, e := range m.Endpoints {
			was := old.Endpoints[i].Prices // not e, whose price can be wrong
			listed := was.Prompt == m.Prices.Prompt && was.Completion == m.Prices.Completion
			card := e.Prices.Card(e.PriceTiers)
			long := card.At(300000, time.Now())
			var input, output float64
			for _, c := range card.Reachable(func() int { return 300000 }) {
				input, output = max(input, c.Prompt), max(output, c.DearestOutput())
			}
			want := was.Card(nil)
			want.UnknownPrice = m.Prices.UnknownPrice
			if listed {
				same++
				want = m.Prices.Card(m.PriceTiers).At(300000, time.Now())
			} else {
				own++
			}
			if long.Prompt != want.Prompt || long.Completion != want.Completion || long.ImageOutput != want.ImageOutput || long.CacheWrite1h != want.CacheWrite1h {
				t.Errorf("%s charged at %+v, want %+v", e.ID, long, want)
			}
			if e.Prices.UnknownPrice != m.Prices.UnknownPrice {
				t.Errorf("%s: unknown price %t, want %t", e.ID, e.Prices.UnknownPrice, m.Prices.UnknownPrice)
			}
			if (id == "openai/gpt-5.4" || strings.HasPrefix(id, "qwen/")) && input < 5e-6 || id == "google/gemini-3.1-flash-image" && output != 6e-5 {
				t.Errorf("%s held at %g and %g a token", e.ID, input, output)
			}
			if len(old.Endpoints[i].PriceTiers) != 0 {
				t.Error("the refresh changed the earlier version of the list")
			}
		}
		if same == 0 || own == 0 {
			t.Errorf("%s: %d endpoints at the listed price and %d with their own, want some of each", id, same, own)
		}
	}
}

// Schema 1 dropped steps and lines the parser of its time did not know, so its
// prices must not serve after an upgrade.
func TestSnapshotWithoutPriceStepsIsNotServed(t *testing.T) {
	dir := t.TempDir()
	open := func() *Store {
		s := NewStore()
		if err := s.Configure(Options{SnapshotDir: dir, Providers: []string{"openrouter"}}); err != nil {
			t.Fatal(err)
		}
		return s
	}
	s := open()
	s.Put(&Snapshot{ProviderID: "openrouter", CatalogSource: SourceOpenRouter, Source: OriginLive, FetchedAt: time.Now(),
		Models: map[string]*Model{"acme/m": {ID: "acme/m", Prices: Prices{Prompt: 1e-6, Completion: 2e-6}}}})
	if !open().Load().ServesManaged("openrouter", "acme/m") {
		t.Fatal("a current snapshot must be served again after a restart")
	}
	p, err := newPersister(dir)
	if err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(persistedSnapshot{PricingSchema: 1, Catalog: s.Load()})
	if err != nil {
		t.Fatal(err)
	}
	f, err := os.Create(p.snapshotPath(s.Load().ID()))
	if err != nil {
		t.Fatal(err)
	}
	z := gzip.NewWriter(f)
	_, werr := z.Write(b)
	if cerr := z.Close(); werr != nil || cerr != nil || f.Close() != nil {
		t.Fatal(werr, cerr)
	}
	if open().Load().ServesManaged("openrouter", "acme/m") {
		t.Fatal("a snapshot of the earlier price format was served")
	}
}

// Only Vercel and the price cards list what one image costs. Every other list is
// in OpenRouter's shape, whose price is per token of an image.
func TestAnImagePriceIsPerTokenButForVercelAndPriceCards(t *testing.T) {
	for source, perToken := range map[string]bool{SourceOpenRouter: true, SourceOpenAICompatible: true, "": true, SourceVercel: false, SourcePriceCard: false} {
		store := NewStore()
		store.Put(&Snapshot{ProviderID: "p", CatalogSource: source, FetchedAt: time.Now(), Models: map[string]*Model{
			"draws": {ID: "draws", Prices: Prices{Prompt: 1e-6, Completion: 1e-6, Image: 0.04}},
			"chats": {ID: "chats", Prices: Prices{Prompt: 1e-6, Completion: 1e-6}}}})
		if card, ok := store.PriceCard("p", "draws", ""); !ok || card.Image != 0.04 || card.ImagePerToken != perToken {
			t.Errorf("%q: card %+v, want an image price per token: %v", source, card, perToken)
		}
		if card, _ := store.PriceCard("p", "chats", ""); card.ImagePerToken {
			t.Errorf("%q: a card without an image price has one per token", source)
		}
	}
}
