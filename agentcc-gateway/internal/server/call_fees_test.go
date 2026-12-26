package server

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Some calls on credits cost a fee beside their tokens: a model that searches by
// itself, and a PDF for a model that takes no files, which is read for a fee per page.

const (
	readsFiles = "anthropic/claude-opus-5.5"
	noFiles    = "deepseek/deepseek-chat" // $0.32/$0.89, 163,840 tokens of context
	pageFee    = 0.0022
)

// pdfFile is a file part with a PDF of that many pages.
func pdfFile(pages int) string {
	var b strings.Builder
	b.WriteString("%PDF-1.7\n")
	for i := range pages {
		fmt.Fprintf(&b, "%d 0 obj\n<</Type/Page/Parent 9999 0 R>>\nendobj\n", i+1)
	}
	b.WriteString("startxref\n9\n%%EOF")
	return `{"type":"file","file":{"filename":"a.pdf","file_data":"data:application/pdf;base64,` + base64.StdEncoding.EncodeToString([]byte(b.String())) + `"}}`
}

const (
	pdfLink = `{"type":"file","file":{"filename":"a.pdf","file_data":"https://files.test/a.pdf"}}`
	// cutPDF has no end, so nobody can say how many pages it has.
	cutPDF = `{"type":"file","file":{"filename":"a.pdf","file_data":"data:application/pdf;base64,JVBERi0xLjcKMSAwIG9iago8PC9UeXBlL1BhZ2U+PgplbmRvYmoK"}}`
	hiText = `{"type":"text","text":"hi"}`
)

// officeFile is above the size up to which a file's fields are read with its data.
var officeFile = `{"type":"file","file":{"file_id":null,"file_data":"data:application/vnd.openxmlformats-officedocument.wordprocessingml.document;base64,` +
	strings.Repeat("UEsD", 25_000) + `"}}`

func feeBody(model string, parts ...string) string {
	return fmt.Sprintf(`{"model":%q,"max_tokens":1000,"messages":[{"role":"user","content":[%s]}]}`, model, strings.Join(append([]string{hiText}, parts...), ","))
}

// newFeeGateway has the models of the bundled list, and orgMax as the org's own
// limit for a call when it is above 0.
func newFeeGateway(t *testing.T, orgMax float64) *managedTestGateway {
	t.Helper()
	cfg := managedOptIn()
	if orgMax > 0 {
		cfg.ManagedModels.MaxCallCostUSD = &orgMax
	}
	return newFeeGatewayWith(t, cfg)
}

func newFeeGatewayWith(t *testing.T, cfg *tenant.OrgConfig) *managedTestGateway {
	t.Helper()
	all, _, err := catalog.BundledOpenRouter()
	if err != nil {
		t.Fatal(err)
	}
	g := newCappedLimitGateway(t, cfg)
	installBillabilityModels(all)(t, g)
	g.grant(t, "org-m", plentyMicros)
	return g
}

// What the provider charges for a call is never more than was held for it.
func TestCreditHoldCoversTheFeesOfACall(t *testing.T) {
	for _, tc := range []struct {
		name, model string
		parts       []string
		prompt      int     // tokens that the provider counts
		usd         float64 // what it charges
	}{
		{"a PDF of 120 pages", readsFiles, []string{pdfFile(120)}, 360_000, 360_000*4e-6 + 1_000*20e-6},
		{"the fee for 40 pages", noFiles, []string{pdfFile(40)}, 120_000, 120_000*0.32e-6 + 1_000*0.89e-6 + 40*pageFee},
		{"the fee for a link", noFiles, []string{pdfLink}, 120_000, 120_000*0.32e-6 + 1_000*0.89e-6 + 50*pageFee},
		{"the fee for two files", noFiles, []string{pdfFile(30), pdfLink}, 160_000, 160_000*0.32e-6 + 1_000*0.89e-6 + 80*pageFee},
		{"sonar", "perplexity/sonar", nil, 10, 10e-6 + 1_000e-6 + 0.005},
		{"sonar-pro", "perplexity/sonar-pro", nil, 10, 10*3e-6 + 1_000*15e-6 + 0.005},
		{"sonar-pro-search", "perplexity/sonar-pro-search", nil, 10, 10*3e-6 + 1_000*15e-6 + 0.018},
		{"sonar-reasoning-pro", "perplexity/sonar-reasoning-pro", nil, 10, 10*2e-6 + 1_000*8e-6 + 0.005},
		{"deep research", "perplexity/sonar-deep-research", nil, 100_000, 100_000*2e-6 + 1_000*8e-6 + 50*0.005},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newFeeGateway(t, 0)
			var answer upstreamStream = func(w http.ResponseWriter, _ *http.Request, model string) {
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":%d,"completion_tokens":1000,"total_tokens":%d,"cost":%g}}`,
					model, tc.prompt, tc.prompt+1_000, tc.usd)
			}
			g.managed.responseWith.Store(&answer)
			var held int64
			g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
				if hook == hookRewriteUpstream {
					held = g.account(t, "org-m").HeldMicros
				}
			}
			if w := g.chat(t, feeBody(tc.model, tc.parts...), nil); w.Code != http.StatusOK {
				t.Fatalf("HTTP %d: %s", w.Code, w.Body)
			}
			account := g.account(t, "org-m")
			charged := account.SpentMicros
			if want := int64(tc.usd * 1.05e6); charged < want || charged > want+1 || account.HeldMicros != 0 {
				t.Errorf("charged %d, want %d, the fee once; still held %d", charged, want, account.HeldMicros)
			}
			if held < charged {
				t.Errorf("held %d, but the call cost %d", held, charged)
			}
		})
	}
}

// A maximum counts the fees too. Without one no fee is the reason of a refusal.
func TestAMaximumCountsTheFeesOfACall(t *testing.T) {
	const over, unknown = "agent_call_cap_exceeded", "call_cap_unenforceable"
	for _, tc := range []struct {
		name, model string
		parts       []string
		maximum     float64
		code, says  string // "" for a call that is sent
	}{
		{"40 pages, more than the maximum", noFiles, []string{pdfFile(40)}, 0.1, over, ""},
		{"40 pages", noFiles, []string{pdfFile(40)}, 0.2, "", ""},
		{"a link can have 1,000 pages", noFiles, []string{pdfLink}, 1, over, "Inside the request a PDF counts its own pages"},
		{"a link", noFiles, []string{pdfLink}, 2.5, "", ""},
		{"each link has its own pages", noFiles, []string{pdfLink, pdfLink}, 2.5, over, ""},
		{"two links", noFiles, []string{pdfLink, pdfLink}, 5, "", ""},
		{"pages that cannot be counted", noFiles, []string{cutPDF}, 1, over, "could not be counted"},
		{"a link for a model that takes files", readsFiles, []string{pdfLink}, 12, "", ""},
		{"a large Office file with another field", noFiles, []string{officeFile}, 0.1, "", ""},
		{"a document of text blocks", noFiles, []string{`{"type":"document","source":{"type":"content","content":[{"type":"text","text":"hi"}]}}`}, 1, "", ""},
		{"a file that does not say what it is", noFiles, []string{`{"type":"file","file":{"file_data":"YSxiCg=="}}`}, 1, over, "does not say what it is"},
		{"a text file", noFiles, []string{`{"type":"file","file":{"file_data":"data:text/plain;base64,aGk="}}`}, 0.1, "", ""},
		{"a search, more than the maximum", "perplexity/sonar-pro", nil, 0.1285, over, ""},
		{"a search", "perplexity/sonar-pro", nil, 0.14, "", ""},
		{"nobody knows how many searches", "perplexity/sonar-deep-research", nil, 1_000, unknown, "no published number of searches"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for limit, g := range map[string]*managedTestGateway{"none": newFeeGateway(t, 0), "caller": newFeeGateway(t, 0), "org": newFeeGateway(t, tc.maximum)} {
				headers, code := map[string]string{}, tc.code
				switch limit {
				case "none":
					code = ""
				case "caller":
					headers[maxCostHdr] = usdHeader(tc.maximum)
				}
				w := g.chat(t, feeBody(tc.model, tc.parts...), headers)
				if code == "" {
					if w.Code != http.StatusOK {
						t.Errorf("maximum of %s: HTTP %d: %s", limit, w.Code, w.Body)
					}
					continue
				}
				var refusal models.ErrorResponse
				if err := json.Unmarshal(w.Body.Bytes(), &refusal); err != nil {
					t.Fatal(err)
				}
				if w.Code != http.StatusPaymentRequired || refusal.Error.Code != code || g.managed.calls() != 0 || !strings.Contains(refusal.Error.Message, tc.says) {
					t.Errorf("maximum of %s: HTTP %d after %d calls, want %s that says %q: %s", limit, w.Code, g.managed.calls(), code, tc.says, w.Body)
				}
			}
		})
	}
}

// perplexityAPI is an adapter at the address of Perplexity.
type perplexityAPI struct{ providers.Provider }

func (perplexityAPI) BaseURLHost() string { return "api.perplexity.ai" }

// newPerplexityGateway is maxRunGateway with an own key at Perplexity.
func newPerplexityGateway(t *testing.T, up *billingUpstream, o maxOptions) (*Server, func(run string) redisstate.AgentBudgetState) {
	t.Helper()
	srv, run := maxRunGateway(t, up, o)
	pc := config.ProviderConfig{BaseURL: up.URL, APIKey: "dummy", APIFormat: "openai", Models: []string{"sonar-pro", "sonar-deep-research"}}
	p, err := openai.New("perplexity", pc)
	if err != nil {
		t.Fatal(err)
	}
	srv.handlers.registry.RegisterProvider("perplexity", perplexityAPI{p}, pc.Models)
	return srv, run
}

// On an own key a maximum for one call counts the search of a sonar model too. A
// model with an unknown number of searches is refused only then: in a run its
// call goes out as before, and without a maximum too.
func TestAMaximumCountsTheSearchOnAnOwnKey(t *testing.T) {
	srv, _ := newPerplexityGateway(t, startBillingUpstream(t), maxOptions{})
	for i, tc := range []struct {
		model   string
		headers []string
		code    string // "" for a call that is sent
	}{
		{"sonar-pro", nil, ""},
		{"sonar-pro", []string{maxCostHdr, "0.15"}, ""},
		{"sonar-pro", []string{maxCostHdr, "0.13"}, "agent_call_cap_exceeded"},
		{"sonar-pro", []string{"x-agentcc-run-id", "a", "x-agentcc-budget-usd", "0.13"}, "agent_budget_exhausted"},
		{"sonar-deep-research", nil, ""},
		{"sonar-deep-research", []string{maxCostHdr, "100"}, "call_cap_unenforceable"},
		{"sonar-deep-research", []string{"x-agentcc-budget-usd", "100"}, "call_cap_unenforceable"},
		{"sonar-deep-research", []string{"x-agentcc-run-id", "b", "x-agentcc-budget-usd", "100"}, ""},
	} {
		w := maxCall(srv, "/v1/chat/completions", maxBody(tc.model, "hi", "", false), tc.headers...)
		if tc.code == "" && w.Code == http.StatusOK || tc.code != "" && w.Code == http.StatusPaymentRequired && errorCode(t, w) == tc.code {
			continue
		}
		t.Errorf("%d, %s %v: HTTP %d, want %q: %s", i, tc.model, tc.headers, w.Code, tc.code, w.Body)
	}
}

// The fee for reading a PDF counts on an own key at OpenRouter, for the models that
// this gateway's catalogue lists without files.
func TestAMaximumCountsTheReadingFeeOnAnOwnKey(t *testing.T) {
	for _, tc := range []struct {
		part    string
		maximum float64
		code    int
	}{
		{pdfFile(40), 0, 200}, {pdfFile(40), 0.1, 402}, {pdfFile(40), 0.2, 200}, {pdfLink, 1, 402}, {pdfLink, 2.5, 200},
	} {
		cfg := managedOptIn()
		cfg.Providers = map[string]*tenant.ProviderConfig{"openrouter": {APIKey: "org-openrouter-key", APIFormat: "openai", Models: []string{noFiles}, Enabled: true}}
		g := newFeeGatewayWith(t, cfg)
		headers := map[string]string{}
		if tc.maximum > 0 {
			headers[maxCostHdr] = usdHeader(tc.maximum)
		}
		w := g.chat(t, feeBody(noFiles, tc.part), headers)
		if w.Code != tc.code || g.account(t, "org-m").SpentMicros != 0 {
			t.Errorf("%.60s, maximum $%g: HTTP %d, want %d, and %d credits: %s", tc.part, tc.maximum, w.Code, tc.code, g.account(t, "org-m").SpentMicros, w.Body)
		}
	}
}

// A call that goes to three models reads its PDF once.
func TestThreeHopsReadAPDFOnce(t *testing.T) {
	cfg := managedOptIn()
	second, third := "deepseek/deepseek-v3.2", "deepseek/deepseek-chat-v3-0324"
	cfg.Routing = &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{noFiles: {second, third}}}
	g := newFeeGatewayWith(t, cfg)
	g.managed.failFor.Store(noFiles, http.StatusServiceUnavailable)
	g.managed.failFor.Store(second, http.StatusServiceUnavailable)
	var pages []int
	g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
		if hook == hookRewriteUpstream && len(rc.Billing.PDFs) == 1 {
			pages = append(pages, rc.Billing.PDFs[0].Pages)
			rc.Billing.PDFs[0].Pages++ // a hop that reads the file again finds 40
		}
	}
	w := g.chat(t, feeBody(noFiles, pdfFile(40)), nil)
	if w.Code != http.StatusOK || g.managed.calls() != 3 || fmt.Sprint(pages) != "[40 41 42]" {
		t.Errorf("HTTP %d after %d calls, pages %v; want 3 calls and one read: %s", w.Code, g.managed.calls(), pages, w.Body)
	}
}

// Only a model whose inputs the catalogue lists without a file takes none.
func TestManagedNoFiles(t *testing.T) {
	g := newFeeGateway(t, 0)
	m := *testCatalogModels[limitModel]
	m.InputModalities = nil
	installBillabilityModels(map[string]*catalog.Model{"acme/silent": &m, "acme/text": testCatalogModels[sureCheap]})(t, g)
	for id, want := range map[string]bool{"acme/silent": false, "acme/text": true, "acme/unlisted": false} {
		if got := g.srv.handlers.ManagedNoFiles("openrouter", id); got != want {
			t.Errorf("ManagedNoFiles(%s) = %v, want %v", id, got, want)
		}
	}
}

// A balance that is too low for a fee, or for the pages that a file says it has,
// refuses no call: it is then held at its estimate, as before.
func TestAFeeAboveTheBalanceRefusesNoCall(t *testing.T) {
	lie := `{"type":"file","file":{"file_data":"data:application/pdf;base64,` +
		base64.StdEncoding.EncodeToString([]byte("%PDF-1.7\n1 0 obj\n<</Type/Pages/Kids[2 0 R]/Count 1000000>>\nendobj\nstartxref\n9\n%%EOF")) + `"}}`
	for name, body := range map[string]string{
		"pages": feeBody(noFiles, pdfFile(120)), "a link": feeBody(noFiles, pdfLink), "a false number of pages": feeBody(readsFiles, lie),
		"searches": feeBody("perplexity/sonar-deep-research"), "pages that cannot be counted": feeBody(noFiles, cutPDF),
	} {
		for _, balance := range []int64{plentyMicros, 100_000} {
			g := newFeeGateway(t, 0)
			g.grant(t, "org-m", balance)
			var held int64
			g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
				if hook == hookRewriteUpstream {
					held = g.account(t, "org-m").HeldMicros
				}
			}
			w := g.chat(t, body, nil)
			if low := balance == 100_000; w.Code != http.StatusOK || held <= 0 || low != (held <= balance && held <= 100_000) {
				t.Errorf("%s, balance %d: HTTP %d, held %d: %s", name, balance, w.Code, held, w.Body)
			}
		}
	}
}

// The larger hold of a PDF leaves less room beside it. A call that fits without that
// hold is told to retry, and is served when the first call has ended.
func TestACallBesideTheHoldOfAPDFIsToldToRetry(t *testing.T) {
	g := newFeeGateway(t, 0)
	g.grant(t, "org-m", 200_000)
	started, finish := make(chan struct{}), make(chan struct{})
	var once sync.Once
	var answer upstreamStream = func(w http.ResponseWriter, _ *http.Request, model string) {
		if model == noFiles {
			close(started)
			<-finish
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15,"cost":0.003}}`, model)
	}
	g.managed.responseWith.Store(&answer)
	end := func() { once.Do(func() { close(finish) }) }
	first := make(chan int, 1)
	go func() { first <- g.chat(t, feeBody(noFiles, pdfFile(40)), nil).Code }()
	t.Cleanup(end)
	select {
	case <-started:
	case code := <-first:
		t.Fatalf("the first call ended before the provider got it: HTTP %d", code)
	}
	second := fmt.Sprintf(`{"model":%q,"max_tokens":6000,"messages":[{"role":"user","content":"hi"}]}`, readsFiles) // estimate: $0.13
	w := g.chat(t, second, nil)
	var refusal struct {
		Error struct {
			Code, Message string
			Metadata      struct {
				LimitSource string `json:"limit_source"`
				RemedyHint  string `json:"remedy_hint"`
			}
		}
	}
	if err := json.Unmarshal(w.Body.Bytes(), &refusal); err != nil {
		t.Fatal(err)
	}
	if e := refusal.Error; w.Code != http.StatusPaymentRequired || e.Code != "managed_credits_insufficient" || e.Message != models.CreditsInFlightMessage(false) ||
		e.Metadata.LimitSource != models.LimitSourceInFlight || e.Metadata.RemedyHint != "retry" || w.Header().Get("Retry-After") != "2" {
		t.Errorf("beside the hold: HTTP %d, Retry-After %q: %s", w.Code, w.Header().Get("Retry-After"), w.Body)
	}
	end()
	if code := <-first; code != http.StatusOK {
		t.Errorf("the first call: HTTP %d", code)
	}
	if w := g.chat(t, second, nil); w.Code != http.StatusOK {
		t.Errorf("after the first call: HTTP %d: %s", w.Code, w.Body)
	}
}

// The org's own limit for a call covers credits. A call on an own key is checked by
// its estimate there.
func TestTheOrgsLimitLeavesDeepResearchOnAnOwnKey(t *testing.T) {
	limit := 1.0
	srv, _ := newPerplexityGateway(t, startBillingUpstream(t), maxOptions{org: &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{MaxCallCostUSD: &limit}}})
	if w := maxCall(srv, "/v1/chat/completions", maxBody("sonar-deep-research", "hi", "", false)); w.Code != http.StatusOK {
		t.Errorf("HTTP %d: %s", w.Code, w.Body)
	}
}

// A run on an own key holds the listed price of a search, $0.014 for sonar-pro. After
// the call it counts what is recorded, which has no such price, for every hop.
func TestARunNeverCountsTheListedPriceOfASearch(t *testing.T) {
	const fee = 14_000
	for _, tc := range []struct {
		name          string
		models        []string // the last answers
		lost          bool     // the first gets no answer; else it ends with a status
		usage         bool
		tokens, spent int64 // the most that the tokens of all attempts cost, and what the run counts
	}{
		{"one hop, no usage", []string{"sonar-pro"}, false, false, 121_794, 121_794},
		{"one hop", []string{"sonar-pro"}, false, true, 121_794, 15_225},
		{"a fallback, no usage", []string{"gpt-cheap", "sonar-pro"}, false, false, 121_794, 121_794},
		{"a fallback", []string{"gpt-cheap", "sonar-pro"}, false, true, 121_794, 15_225},
		{"after a lost attempt, no usage", []string{"gpt-cheap", "sonar-pro"}, true, false, 126_392, 126_392},
		{"lost, then a model without a fee", []string{"sonar-pro", "gpt-cheap"}, true, true, 126_392, 125_869},
		{"lost, then a model without a fee and a usage", []string{"sonar-pro", "gpt-cheap"}, true, false, 126_392, 126_392},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := startBillingUpstream(t)
			up.noUsage.Store(!tc.usage)
			if len(tc.models) > 1 {
				up.fail.Store(tc.models[0], http.StatusTooManyRequests)
				if tc.lost {
					up.fail.Store(tc.models[0], hangUp)
				}
			}
			srv, run := newPerplexityGateway(t, up, maxOptions{cost: true, fallbacks: map[string][]string{tc.models[0]: tc.models[1:]}})
			var held int64
			srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
				if hook == hookRewriteUpstream {
					held = run("r").HeldMicros
				}
			}
			w := maxCall(srv, "/v1/chat/completions", maxBody(tc.models[0], "hi", `,"max_tokens":1000`, false), "x-agentcc-run-id", "r", "x-agentcc-budget-usd", "1")
			st := run("r")
			if w.Code != http.StatusOK || len(up.calls()) != len(tc.models) || held != tc.tokens+fee || st.SpentMicros != tc.spent || st.HeldMicros != 0 {
				t.Errorf("HTTP %d, sent %v, held %d, want %d, spent %d, want %d: %s", w.Code, up.calls(), held, tc.tokens+fee, st.SpentMicros, tc.spent, w.Body)
			}
		})
	}
}

// Deep research on credits in a run with a budget is served. The credits hold its
// searches, and the run counts what the call cost.
func TestDeepResearchRunsUnderTheBudgetOfARun(t *testing.T) {
	prefix := fmt.Sprintf("test:fees-run:%d:", time.Now().UnixNano())
	store := redisstate.NewAgentBudgetStore(r7AgentRedis(t, prefix), prefix)
	all, _, err := catalog.BundledOpenRouter()
	if err != nil {
		t.Fatal(err)
	}
	g := newRunLimitGateway(t, managedOptIn(), store)
	installBillabilityModels(all)(t, g)
	g.grant(t, "org-m", plentyMicros)
	var held int64
	g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
		if hook == hookRewriteUpstream {
			held = g.account(t, "org-m").HeldMicros
		}
	}
	body := feeBody("perplexity/sonar-deep-research")
	w := g.chat(t, body, map[string]string{"x-agentcc-run-id": "r", "x-agentcc-budget-usd": "3"})
	st, err := store.Peek(context.Background(), "org-m", "r")
	if err != nil {
		t.Fatal(err)
	}
	if spent := g.account(t, "org-m").SpentMicros; w.Code != http.StatusOK || held < 262_500 || st.SpentMicros != spent || spent == 0 || st.HeldMicros != 0 {
		t.Errorf("HTTP %d, credits held %d, charged %d, run %+v: %s", w.Code, held, spent, st, w.Body)
	}
	w = g.chat(t, body, map[string]string{"x-agentcc-run-id": "r", "x-agentcc-budget-usd": "3", maxCostHdr: "2"})
	if w.Code != http.StatusPaymentRequired || errorCode(t, w) != "call_cap_unenforceable" {
		t.Errorf("with a maximum for the call: HTTP %d: %s", w.Code, w.Body)
	}
}

// Without a maximum nobody reads a PDF for a call on an own key.
func TestAPDFOnAnOwnKeyIsNotReadWithoutAMaximum(t *testing.T) {
	cfg := managedOptIn()
	cfg.Providers = map[string]*tenant.ProviderConfig{"openrouter": {APIKey: "org-openrouter-key", APIFormat: "openai", Models: []string{noFiles}, Enabled: true}}
	for _, maximum := range []string{"", "0.2"} {
		g, read := newFeeGatewayWith(t, cfg), -1
		g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
			if hook == hookRewriteUpstream {
				read = len(rc.Billing.PDFs)
			}
		}
		headers, want := map[string]string{}, 0
		if maximum != "" {
			headers[maxCostHdr], want = maximum, 1
		}
		if w := g.chat(t, feeBody(noFiles, pdfFile(40)), headers); w.Code != http.StatusOK || read != want {
			t.Errorf("maximum %q: HTTP %d, %d files read, want %d: %s", maximum, w.Code, read, want, w.Body)
		}
	}
}
