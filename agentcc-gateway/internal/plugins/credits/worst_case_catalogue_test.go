package credits

// This offline exporter deliberately lives beside primaryEstimate: the report
// reads the same seeded catalogue, eligibility rules and held card as admission.
// It can also be overlaid unchanged on a CAT-2 checkout; reflection only handles
// fields absent from the stock binary, never reimplements catalogue policy.
import (
	"bytes"
	"cmp"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/routing/reqopts"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type holdRow struct {
	Model        string              `json:"model"`
	Scenario     string              `json:"scenario"`
	Input        int                 `json:"input_tokens"`
	Output       int                 `json:"output_tokens"`
	Price        models.PriceCard    `json:"price"`
	Markup       int                 `json:"markup_bps"`
	Inclusive    map[string]any      `json:"inclusive,omitempty"`
	N            int                 `json:"n"`
	Images       int                 `json:"images"`
	GoMicros     int64               `json:"go_micros"`
	HoldMicros   int64               `json:"hold_micros,omitempty"`
	Modalities   []string            `json:"modalities,omitempty"`
	InputImages  int                 `json:"input_images"`
	ProviderOnly string              `json:"provider_only,omitempty"`
	Endpoints    []holdEndpointProof `json:"endpoints,omitempty"`
}

// Trusted card fields intentionally have json:"-" in production. Export them
// explicitly in this TEST-ONLY receipt so parity checks do not lose evidence.
type holdEndpointProof struct {
	Ref          models.EndpointRef `json:"ref"`
	ExplicitFree bool               `json:"explicit_free"`
	Inclusive    any                `json:"inclusive,omitempty"`
}

func holdEndpointProofs(refs []models.EndpointRef) []holdEndpointProof {
	var out []holdEndpointProof
	for _, ref := range refs {
		proof := holdEndpointProof{Ref: ref, ExplicitFree: ref.Price.ExplicitFree}
		if q := reflect.ValueOf(ref.Price).FieldByName("Inclusive"); q.IsValid() && !q.IsNil() {
			proof.Inclusive = q.Interface()
		}
		out = append(out, proof)
	}
	return out
}

// Each real top-five set is evaluated separately so the exported pin is an
// actual request, not a synthetic union. Endpoint IDs are NOT unique prices.
type holdEndpointSet struct {
	Only    string
	Verdict eligibility.Verdict
}

func holdEligibleSets(in eligibility.Input, initial eligibility.Verdict) []holdEndpointSet {
	out := []holdEndpointSet{{Verdict: initial}}
	seen := map[string]bool{"": true}
	for _, e := range in.Entry.Endpoints {
		tag := e.Tag
		if tag == "" {
			tag = e.UpstreamProvider
		}
		if seen[tag] {
			continue
		}
		seen[tag] = true
		in.Prefs = &models.ProviderPrefs{Only: []string{tag}}
		if v := eligibility.Check(&in); v.OK {
			out = append(out, holdEndpointSet{Only: tag, Verdict: v})
		}
	}
	return out
}

// Exact per-object conversion from server/hook_policy.go:applyVerdict,
// including trusted explicit-free handling. Never re-fetch a card by ID.
func holdEndpointRefs(v eligibility.Verdict, snapshot string) []models.EndpointRef {
	var refs []models.EndpointRef
	for _, e := range v.EndpointSet(eligibility.MaxEndpointSet) {
		card := eligibility.PriceCard(e, snapshot)
		if v.Price != nil {
			card.SnapshotID = v.Price.SnapshotID
			card.ExplicitFree = v.Price.ExplicitFree && e.Prices == (catalog.Prices{})
			if q := reflect.ValueOf(&card).Elem().FieldByName("Inclusive"); q.IsValid() {
				q.Set(reflect.ValueOf(*v.Price).FieldByName("Inclusive"))
			}
		}
		refs = append(refs, models.EndpointRef{ID: e.ID, UpstreamProvider: e.UpstreamProvider, ProviderName: e.ProviderName, Price: card})
	}
	return refs
}

// holdInclusiveFields is the card's inclusive quote as a field map, or nil
// for a token-priced card (or a checkout whose card has no such field).
func holdInclusiveFields(card models.PriceCard) map[string]any {
	iv := reflect.ValueOf(card).FieldByName("Inclusive")
	if !iv.IsValid() || iv.IsNil() {
		return nil
	}
	q := map[string]any{}
	v := iv.Elem()
	for i := 0; i < v.NumField(); i++ {
		q[v.Type().Field(i).Name] = v.Field(i).Interface()
	}
	return q
}

// holdRaceEvery spaces the plain spread a -race run sweeps on top of one
// listing per pricing shape.
const holdRaceEvery = 40

// holdRaceNamed are listings another test reads from the export by name.
var holdRaceNamed = map[string]bool{holdDuplicateEndpointModel: true}

// holdRaceSet is the part of the catalogue a -race run sweeps.
type holdRaceSet struct {
	keep     map[string]bool   // listing id -> swept
	shape    map[string]string // eligible listing id -> pricing shape
	shapes   []string          // every pricing shape, in sweep order
	eligible int
}

// holdPricingShape names the pricing path a listing takes through admission:
// token or inclusive pricing, the rates its card sets, price tiers, and
// endpoints priced apart from the model (or explicitly free).
func holdPricingShape(m *catalog.Model, card models.PriceCard, q map[string]any) string {
	var b strings.Builder
	fmt.Fprintf(&b, "source=%s explicit_free=%t rates=", card.Source, card.ExplicitFree)
	v := reflect.ValueOf(card)
	for i := 0; i < v.NumField(); i++ {
		if f := v.Field(i); f.Kind() == reflect.Float64 && f.Float() != 0 {
			b.WriteString(v.Type().Field(i).Name + ",")
		}
	}
	if q == nil {
		b.WriteString(" token")
	} else {
		generation, _ := q["Generation"].(string)
		router, _ := q["RouterUniverse"].(string)
		limit, _ := q["OutputLimit"].(int64)
		fmt.Fprintf(&b, " inclusive generation=%t router=%t output_limit=%t", generation != "", router != "", limit > 0)
	}
	tiers, apart := len(m.PriceTiers) > 0, false
	for _, e := range m.Endpoints {
		tiers = tiers || len(e.PriceTiers) > 0
		apart = apart || e.Prices != m.Prices || e.Prices == (catalog.Prices{})
	}
	fmt.Fprintf(&b, " tiers=%t endpoint_prices=%t", tiers, apart)
	return b.String()
}

// holdRaceSample picks the listings a -race run sweeps. The race detector
// slows the sweep past twenty minutes, over go test's default package
// timeout, and the race step looks for unsynchronised access rather than
// per-model arithmetic, which the plain build checks on every listing.
// Every pricing shape still runs, on its cheapest listing (each eligible
// endpoint set re-reads a full-context prompt), with every holdRaceEvery-th
// eligible listing in sweep order and the listings other tests read by name.
func holdRaceSample(t *testing.T, cat *catalog.Catalog, now time.Time) holdRaceSet {
	t.Helper()
	type pick struct {
		id   string
		cost int
	}
	cheapest := map[string]pick{}
	set := holdRaceSet{keep: map[string]bool{}, shape: map[string]string{}}
	for _, snap := range cat.Snapshots() {
		ids := make([]string, 0, len(snap.Models))
		for id := range snap.Models {
			ids = append(ids, id)
		}
		sort.Strings(ids)
		for _, id := range ids {
			m := snap.Models[id]
			if !cat.ServesManaged(snap.ProviderID, id) || !m.Servable(now) {
				continue
			}
			card, ok := cat.PriceCard(snap.ProviderID, id, "")
			if !ok {
				continue // the sweep itself fails on this listing
			}
			shape := holdPricingShape(m, card, holdInclusiveFields(card))
			set.shape[id] = shape
			tags := map[string]bool{}
			for _, e := range m.Endpoints {
				tag := e.Tag
				if tag == "" {
					tag = e.UpstreamProvider
				}
				tags[tag] = true
			}
			cost := m.ContextLength * (1 + len(tags))
			if p, seen := cheapest[shape]; !seen || cost < p.cost {
				if !seen {
					set.shapes = append(set.shapes, shape)
				}
				cheapest[shape] = pick{id, cost}
			}
			if set.eligible%holdRaceEvery == 0 || holdRaceNamed[id] {
				set.keep[id] = true
			}
			set.eligible++
		}
	}
	for _, p := range cheapest {
		set.keep[p.id] = true
	}
	t.Logf("race build: sweeping %d of %d eligible listings (cheapest of %d pricing shapes, every %dth listing, %d named)",
		len(set.keep), set.eligible, len(set.shapes), holdRaceEvery, len(holdRaceNamed))
	return set
}

// logUncovered names each pricing shape whose swept listings all ended
// blocked, so a catalogue change that narrows the sample shows in the log.
func (s holdRaceSet) logUncovered(t *testing.T, rows []holdRow) {
	t.Helper()
	covered := map[string]bool{}
	for _, r := range rows {
		covered[s.shape[r.Model]] = true
	}
	for _, shape := range s.shapes {
		if !covered[shape] {
			t.Logf("race build: no admitted row for pricing shape %q", shape)
		}
	}
	t.Logf("race build: %d rows cover %d of %d pricing shapes", len(rows), len(covered), len(s.shapes))
}

func TestWorstCaseEligiblePinsIncludeDegraded(t *testing.T) {
	entry := &catalog.Model{ID: "vendor/model", Prices: catalog.Prices{Prompt: 1e-6, Completion: 1e-6}, Endpoints: []catalog.Endpoint{
		{ID: "up", Tag: "up", Source: catalog.SourceOpenRouter, Prices: catalog.Prices{Prompt: 1e-6, Completion: 1e-6}},
		{ID: "down", Tag: "down", Source: catalog.SourceOpenRouter, Status: -1, Prices: catalog.Prices{Prompt: 2e-6, Completion: 2e-6}},
	}}
	in := eligibility.Input{Model: entry.ID, ProviderID: "openrouter", Managed: true, Aggregator: true, Entry: entry,
		Org: &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}, Request: &models.ChatCompletionRequest{Model: entry.ID}}
	v := eligibility.Check(&in)
	if !v.OK || len(v.EndpointSet(5)) != 1 {
		t.Fatalf("initial tier: %+v", v)
	}
	for _, set := range holdEligibleSets(in, v) {
		if set.Only == "down" && len(set.Verdict.EndpointSet(5)) == 1 {
			return
		}
	}
	t.Fatal("degraded caller pin was dropped")
}

func TestWorstCaseCatalogueExport(t *testing.T) {
	cfg := config.DefaultConfig()
	variant := "stock"
	if os.Getenv("HOLD_CAT2") == "1" {
		v := reflect.ValueOf(&cfg.Managed).Elem().FieldByName("CatalogueFamilies")
		if !v.IsValid() {
			t.Fatal("this checkout does not implement CAT-2")
		}
		v.Set(reflect.ValueOf([]string{"cat2"}))
		variant = "cat2-on"
	}
	at := "2026-11-03"
	if v := os.Getenv("HOLD_AS_OF"); v != "" {
		at = v
	}
	now, err := time.Parse(time.DateOnly, at)
	if err != nil {
		t.Fatal(err)
	}
	sources := []catalog.Source{{ProviderID: "openrouter", Type: "openrouter"}}
	store := catalog.NewStore()
	opts := catalog.OptionsFromConfig(cfg, sources)
	opts.SnapshotDir = ""
	opts.Now = func() time.Time { return now }
	if err := store.Configure(opts); err != nil {
		t.Fatal(err)
	}
	catalog.Seed(store, sources) // embedded snapshots only; no fetch or refresh
	cat := store.Load()
	calendarBytes, err := os.ReadFile("../../../catalog/deprecations.json")
	if err != nil {
		t.Fatal(err)
	}
	shutdowns, err := modeldb.ParseDeprecations(calendarBytes)
	if err != nil {
		t.Fatal(err)
	}
	p := New(true, nil)
	settings := DefaultSettings()
	settings.MarkupPercent = cfg.Managed.MarkupPercent
	settings.ReserveDefaultOutputTokens = cfg.Managed.ReserveDefaultOutputTokens
	p.SetSettings(settings)
	p.SetPrices(store.PriceCard)
	p.SetMaxOutput(func(provider, id string) int { m, _ := cat.Get(provider, id); return m.MaxOutputTokens })
	p.SetContextLength(func(provider, id string) int { m, _ := cat.Get(provider, id); return m.ContextLength })
	orgLedger := NewOrgLedger(billing.NewMemoryLedger())
	orgLedger.SetMicros("synthetic-audit", 1_000_000_000_000)
	p.SetOrgLedger(orgLedger, true)
	var holdSeq atomic.Int64
	org := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}
	var sample holdRaceSet
	if raceEnabled {
		sample = holdRaceSample(t, cat, now)
	}
	// The listings run at the same time: each one re-reads a full-context prompt.
	var (
		mu       sync.Mutex
		rows     []holdRow
		blocked  = map[string]string{}
		listings []func(t *testing.T)
	)
	block := func(id, why string) {
		mu.Lock()
		defer mu.Unlock()
		blocked[id] = why
	}
	add := func(row holdRow) {
		mu.Lock()
		defer mu.Unlock()
		rows = append(rows, row)
	}
	for _, snap := range cat.Snapshots() {
		ids := make([]string, 0, len(snap.Models))
		for id := range snap.Models {
			ids = append(ids, id)
		}
		sort.Strings(ids)
		sweep := func(t *testing.T, id string) {
			m := snap.Models[id]
			if !cat.ServesManaged(snap.ProviderID, id) || !m.Servable(now) {
				block(id, "blocked/expired/unpriced/unsupported (ServesManaged + Servable)")
				return
			}
			card, ok := cat.PriceCard(snap.ProviderID, id, "")
			if !ok {
				t.Fatalf("eligible listing has no admission card: %s", id)
			}
			if raceEnabled && !sample.keep[id] {
				return
			}
			q := holdInclusiveFields(card)
			for _, scenario := range []string{"default-output", "max-output"} {
				out := billing.DefaultMaxOut(m.MaxOutputTokens, cfg.Managed.ReserveDefaultOutputTokens)
				if scenario == "max-output" && m.MaxOutputTokens > 0 {
					out = m.MaxOutputTokens
				}
				input := m.ContextLength
				if input < 7 {
					t.Fatalf("no declared input envelope: %s", id)
				}
				req := &models.ChatCompletionRequest{Model: id}
				if scenario == "max-output" {
					req.MaxTokens = &out
				}
				content, _ := json.Marshal(strings.Repeat("x", (input-7)*4))
				req.Messages = []models.Message{{Role: "user", Content: content}}
				if q != nil {
					if scenario == "default-output" {
						continue
					} // inclusive admission requires an explicit cap
					out = 65536
					if v, ok := q["OutputLimit"].(int64); ok && v > 0 && int(v) < out {
						out = int(v)
					}
					req.MaxTokens = &out
				}
				policy := eligibility.Input{Model: id, ProviderID: snap.ProviderID,
					Managed: true, Aggregator: true, Entry: m, Org: org, Request: req, Now: now, Shutdowns: shutdowns, Host: "openrouter"}
				verdict := eligibility.Check(&policy)
				if !verdict.OK {
					block(id, verdict.Code+": "+verdict.Reason)
					continue
				}
				rc := &models.RequestContext{Provider: snap.ProviderID, Model: id, Request: req, Metadata: map[string]string{"org_id": "synthetic-audit"}}
				rc.Billing.ReservePrice = &card
				if q == nil {
					if err := reqopts.CheckManaged(req, &models.RoutingOptions{}, nil); err != nil {
						t.Fatal(err)
					}
					var best holdRow
					tokens := billing.EstimateInputTokens(req)
					for _, set := range holdEligibleSets(policy, verdict) {
						// server/hook_policy.go:judge attaches the trusted model card
						// AFTER eligibility.Check, including its explicit-free marker.
						set.Verdict.Price = &card
						rc.Billing.ReservePrice = set.Verdict.Price
						rc.Billing.EndpointSet = holdEndpointRefs(set.Verdict, cat.ID())
						epSet := set.Verdict.EndpointSet(eligibility.MaxEndpointSet)
						rc.Billing.EndpointMaxOutput, rc.Billing.EndpointContext = eligibility.LowestLimits(epSet)
						est := p.primaryEstimate(rc)
						if !est.Priced {
							t.Fatalf("eligible token model refused: %s pin=%s", id, set.Only)
						}
						seq := holdSeq.Add(1)
						reqCopy := *req
						holdRC := models.AcquireRequestContext()
						holdRC.Provider, holdRC.Model, holdRC.RequestID, holdRC.Request = snap.ProviderID, id, fmt.Sprintf("audit-hold-%d", seq), &reqCopy
						holdRC.Metadata["org_id"], holdRC.Metadata["billing_mode"] = "synthetic-audit", models.BillingModeManaged
						holdRC.Billing.ReservePrice = rc.Billing.ReservePrice
						holdRC.Billing.EndpointSet = rc.Billing.EndpointSet
						holdRC.Billing.EndpointMaxOutput = rc.Billing.EndpointMaxOutput
						holdRC.Billing.EndpointContext = rc.Billing.EndpointContext
						if res := p.ProcessRequest(context.Background(), holdRC); res.Error != nil {
							holdRC.Release()
							t.Fatalf("eligible token model hold refused: %s pin=%s: %v", id, set.Only, res.Error)
						}
						actualHold := holdRC.Billing.HoldMicros
						p.Void(holdRC, "audit")
						holdRC.Release()
						if best.Model == "" || est.Micros > best.GoMicros {
							best = holdRow{Model: id, Scenario: scenario, Input: tokens, Output: billing.OutputCap(req, out), Price: *rc.Billing.ReservePrice, Markup: settings.markupBps(), N: 1, GoMicros: est.Micros, HoldMicros: actualHold, ProviderOnly: set.Only, Endpoints: holdEndpointProofs(rc.Billing.EndpointSet)}
						}
					}
					add(best)
					continue
				}
				// reqopts/managed_allowlist.go:78-95 is stricter than inclusive.Bound:
				// n must be 1 and modalities is absent from the allowlist. Input
				// image parts remain allowed; inclusive.Bound caps those at 64.
				verdict.Price = &card
				rc.Billing.EndpointSet = holdEndpointRefs(verdict, cat.ID())
				var best holdRow
				maxOutput := out
				if context, ok := q["ContextLimit"].(int64); ok {
					input = int(context)
				}
				n := 1
				req.N = &n
				images := 0
				if generation, _ := q["Generation"].(string); generation == "" {
					parts := make([]map[string]any, 64)
					for i := range parts {
						parts[i] = map[string]any{"type": "image_url", "image_url": map[string]string{"url": "http://127.0.0.1/never-fetched"}}
					}
					req.Messages[0].Content, _ = json.Marshal(parts)
					images = 64
				}
				if err := reqopts.CheckManaged(req, &models.RoutingOptions{}, nil); err != nil {
					t.Fatal(err)
				}
				// Search the greatest admitted output within the model/65536 cap.
				// This retains the inclusive router's independent refusal bounds.
				low, high := 1, maxOutput
				for low <= high {
					out = low + (high-low)/2
					est := p.primaryEstimate(rc)
					if est.Priced {
						if best.Model == "" || est.Micros > best.GoMicros || (est.Micros == best.GoMicros && out > best.Output) {
							best = holdRow{Model: id, Scenario: scenario, Input: input, Output: out, Price: card, Markup: settings.markupBps(), Inclusive: q, N: n, Images: images, GoMicros: est.Micros, HoldMicros: est.Micros, InputImages: images, Endpoints: holdEndpointProofs(rc.Billing.EndpointSet)}
						}
						low = out + 1
					} else {
						high = out - 1
					}
				}
				if best.Model == "" {
					block(id, "inclusive envelope refused")
				} else {
					add(best)
				}
			}
		}
		for _, id := range ids {
			listings = append(listings, func(t *testing.T) { sweep(t, id) })
		}
	}
	if !t.Run("listings", func(t *testing.T) {
		for _, listing := range listings {
			t.Run("", func(t *testing.T) {
				t.Parallel()
				listing(t)
			})
		}
	}) {
		t.FailNow()
	}
	sort.Slice(rows, func(i, j int) bool {
		return cmp.Or(cmp.Compare(rows[i].Model, rows[j].Model), cmp.Compare(rows[i].Scenario, rows[j].Scenario)) < 0
	})
	if len(rows) == 0 {
		t.Fatal("empty enabled catalogue")
	}
	swept := map[string]bool{}
	for _, row := range rows {
		swept[row.Model] = true
	}
	for _, snap := range cat.Snapshots() {
		for id := range snap.Models {
			if !swept[id] && blocked[id] == "" && !raceEnabled {
				t.Errorf("listing %s is neither in the export nor excluded", id)
			}
		}
	}
	if raceEnabled {
		sample.logUncovered(t, rows)
	}
	revisionCmd := exec.Command("git", "rev-parse", "HEAD")
	revisionCmd.Env = append(os.Environ(), "GIT_NO_LAZY_FETCH=1")
	revision, err := revisionCmd.Output()
	if err != nil {
		t.Fatal(err)
	}
	doc := map[string]any{"variant": variant, "as_of": at, "source_revision": strings.TrimSpace(string(revision)), "snapshot_id": cat.ID(), "rows": rows, "excluded": blocked,
		"reserve_default_output_tokens": cfg.Managed.ReserveDefaultOutputTokens, "markup_percent": cfg.Managed.MarkupPercent,
		"unpriced_reserve_usd": cfg.Managed.UnpricedReserveUSD}
	if raceEnabled {
		// Marks an export written by a -race binary as a sample, not the catalogue.
		doc["race_sample"] = map[string]int{"swept": len(sample.keep), "eligible": sample.eligible}
	}
	data, err := json.MarshalIndent(doc, "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	cachedHoldExport = data
	path := os.Getenv("HOLD_EXPORT")
	if path == "" {
		path = filepath.Join(t.TempDir(), "catalogue.json")
	}
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	script := filepath.Join("..", "..", "..", "scripts", "worst_case_hold.py")
	if v := os.Getenv("HOLD_SCRIPT"); v != "" {
		script = v
	}
	cmd := exec.Command("python3", "-I", script, "--catalogue", path, "--check")
	cmd.Stdin = bytes.NewReader(data)
	output, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("catalogue Python/Go parity: %v\n%s", err, output)
	}
	t.Log(string(output))
}
