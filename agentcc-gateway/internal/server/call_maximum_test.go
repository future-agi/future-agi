package server

import (
	"context"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math"
	"math/rand"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The maximum price of a call holds: what the provider bills for all the
// attempts of a call is never above what the caller allowed.

const (
	maxKey     = "sk-call-maximum"
	maxOrg     = "org-call-maximum"
	maxCostHdr = "x-agentcc-max-cost-usd"
)

// maxPrice is the price of the test models per million tokens, in and out.
var maxPrice = map[string][2]float64{
	"gpt-cheap": {1, 4}, "gpt-dear": {5, 20}, "gpt-dearest": {10, 40}, "gpt-same": {1, 4},
	"maker/spare": {5, 20}, // no price without its maker
}

// officialOpenAI is an adapter that answers as api.openai.com does.
type officialOpenAI struct{ *openai.Provider }

func (officialOpenAI) OutputLimitVendor() string { return "openai" }

// registerOfficialOpenAI puts officialOpenAI in the place of the provider openai.
func registerOfficialOpenAI(t *testing.T, registry *providers.Registry, pc config.ProviderConfig) {
	t.Helper()
	p, err := openai.New("openai", pc)
	if err != nil {
		t.Fatal(err)
	}
	registry.RegisterProvider("openai", officialOpenAI{p}, pc.Models)
}

// hangUp is the status of an upstream that takes the call and leaves before its
// answer is complete.
const hangUp = 0

// billingUpstream bills what a provider counts: promptTokens for the prompt, and
// every output token that the call allows (4,000 when it sends no limit).
type billingUpstream struct {
	*httptest.Server
	promptTokens atomic.Int64
	fail         sync.Map    // model -> status
	noUsage      atomic.Bool // the answers report a usage of 0
	mu           sync.Mutex
	sent         []string // "<model> <limit>", limit 0 for none
	usd          float64
}

func startBillingUpstream(t *testing.T) *billingUpstream {
	t.Helper()
	u := &billingUpstream{}
	u.promptTokens.Store(75)
	u.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			return // the model list
		}
		var req struct {
			Model               string
			Stream              bool
			MaxTokens           int `json:"max_tokens"`
			MaxCompletionTokens int `json:"max_completion_tokens"`
		}
		_ = json.NewDecoder(r.Body).Decode(&req)
		limit := max(req.MaxTokens, req.MaxCompletionTokens)
		u.mu.Lock()
		defer u.mu.Unlock()
		u.sent = append(u.sent, fmt.Sprintf("%s %d", req.Model, limit))
		w.Header().Set("Content-Type", "application/json")
		if status, ok := u.fail.Load(req.Model); ok {
			if status == hangUp {
				w.Header().Set("Content-Length", "1000")
				_, _ = w.Write([]byte("{"))
				w.(http.Flusher).Flush() // an answer began: the adapter does not repeat the call
				panic(http.ErrAbortHandler)
			}
			w.WriteHeader(status.(int))
			_, _ = w.Write([]byte(`{"error":{"message":"no","type":"server_error"}}`))
			return
		}
		out := limit
		if out == 0 {
			out = 4_000
		}
		in, price := int(u.promptTokens.Load()), maxPrice[req.Model]
		u.usd += (float64(in)*price[0] + float64(out)*price[1]) / 1e6
		usage := fmt.Sprintf(`{"prompt_tokens":%d,"completion_tokens":%d,"total_tokens":%d}`, in, out, in+out)
		if u.noUsage.Load() {
			usage = `{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0}`
		}
		if req.Stream {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}],\"usage\":%s}\n\ndata: [DONE]\n\n", req.Model, usage)
			return
		}
		fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":%s}`, req.Model, usage)
	}))
	t.Cleanup(u.Close)
	return u
}

// calls is what was sent so far.
func (u *billingUpstream) calls() []string {
	u.mu.Lock()
	defer u.mu.Unlock()
	return append([]string(nil), u.sent...)
}

type maxOptions struct {
	fallbacks map[string][]string
	alias     string // of gpt-dear, "" for none
	retries   int
	unknown   bool // the address is not one that is known to keep the limit
	org       *tenant.OrgConfig
	store     *redisstate.AgentBudgetStore
	dearer    *dearerForTheAttempt
	cost      bool // the cost plugin records what each attempt cost
	unpriced  bool // routing.agents.unpriced_under_cap is allow
}

func newMaxGateway(t *testing.T, up *billingUpstream, o maxOptions) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "max", Key: maxKey, Owner: "t", KeyType: "internal", Metadata: map[string]string{"org_id": maxOrg}}}
	names := []string{"gpt-cheap", "gpt-dear", "gpt-dearest", "gpt-same", "gpt-unlisted", "maker/spare"}
	pc := config.ProviderConfig{BaseURL: up.URL, APIKey: "dummy", APIFormat: "openai", Models: names}
	cfg.Providers["openai"] = pc
	failOn := []int{http.StatusTooManyRequests, http.StatusBadGateway}
	if o.fallbacks != nil {
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"gpt-cheap": {{Provider: "openai", Weight: 1}}}
		cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 1, OnStatusCodes: failOn}
		cfg.Routing.ModelFallbacks = o.fallbacks
	}
	if o.alias != "" {
		cfg.Routing.Targets[o.alias] = []config.RoutingTargetConfig{{Provider: "openai", Weight: 1, ModelOverride: "gpt-dear"}}
	}
	cfg.Routing.Scheduled = config.ScheduledConfig{Enabled: true, WorkerCount: 1, MaxPendingJobs: 10}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if !o.unknown {
		registerOfficialOpenAI(t, registry, pc)
	}
	limit, overrides := 32_000, map[string]modeldb.ModelOverride{}
	for name, price := range maxPrice {
		in, out := price[0]/1e6, price[1]/1e6
		overrides[name] = modeldb.ModelOverride{Provider: "openai", Mode: "chat", MaxInputTokens: &limit, MaxOutputTokens: &limit,
			Pricing: &modeldb.PricingOverride{InputPerToken: &in, OutputPerToken: &out}}
	}
	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(modeldb.New(modeldb.BundledModels, overrides))
	if o.org == nil {
		o.org = &tenant.OrgConfig{}
	}
	if o.retries > 0 {
		o.org.Routing = &tenant.RoutingConfig{Retry: &tenant.RetryConfig{Enabled: true, MaxRetries: o.retries, OnStatusCodes: failOn, InitialDelay: "1ms", MaxDelay: "1ms"}}
	}
	tenants := tenant.NewStore()
	tenants.Set(maxOrg, o.org)
	ks := auth.NewKeyStore(cfg.Auth)
	if o.unpriced {
		o.org.Routing = &tenant.RoutingConfig{Agents: &tenant.AgentsConfig{UnpricedUnderCap: "allow"}}
	}
	var h *Handlers
	cost := costplugin.New(true, mdb.Load, tenants, nil)
	deps := agentbudget.Deps{
		Store:    o.store,
		Settings: agentbudget.Settings{HoldTTL: time.Minute, ReserveDefaultOutputTokens: 4096},
		Prices: func(providerID, model, endpointID string) (models.PriceCard, bool) {
			card, ok := h.Deps().Prices(providerID, model, endpointID)
			if o.dearer != nil {
				card = o.dearer.price(card)
			}
			return card, ok
		},
		MaxOutput: func(_, model string) int {
			_, out, _ := mdb.Load().GetLimits(model)
			return out
		},
		OrgConfig: tenants.Get,
	}
	if o.cost {
		deps.OwnKeyHop = ownKeyHop(cost)
	}
	plugin := agentbudget.New(deps)
	plugins := []pipeline.Plugin{authplugin.New(ks, true), plugin}
	if o.cost {
		plugins = append(plugins, cost)
	}
	if o.dearer != nil {
		plugins = append(plugins, o.dearer)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(plugins...), ks, nil, nil, nil, &mdb, tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	h = srv.handlers
	h.SetRunBudget(plugin)
	return srv
}

// ownKeyHop is the price of an attempt on an own key as cmd/agentcc wires it.
func ownKeyHop(cost *costplugin.Plugin) func(*models.RequestContext, models.AttemptKind, string, string) (admission.Hop, bool) {
	return func(rc *models.RequestContext, kind models.AttemptKind, providerID, model string) (admission.Hop, bool) {
		priced := cost.AdmissionPrice(rc, kind, providerID, model)
		return admission.Hop{Cards: []models.PriceCard{priced.Card}, Tiered: priced.Tiered, Written: priced.Written}, priced.Basis == costplugin.PerToken
	}
}

func maxCall(srv *Server, path, body string, headers ...string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+maxKey)
	for i := 0; i+1 < len(headers); i += 2 {
		req.Header.Set(headers[i], headers[i+1])
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

func maxBody(model, text, extra string, stream bool) string {
	return fmt.Sprintf(`{"model":%q,"stream":%v,"messages":[{"role":"user","content":%q}]%s}`, model, stream, text, extra)
}

func usdHeader(usd float64) string { return fmt.Sprintf("%.6f", usd) }

// densePrompts are texts with the tokens that a provider counts for a byte of
// them: the most of seven public tokenizers, December 2026.
func densePrompts() []struct {
	name, text string
	perByte    float64
} {
	r := rand.New(rand.NewSource(7))
	raw := make([]byte, 3_000)
	r.Read(raw)
	var words, rows []string
	for i := range 250 {
		words = append(words, hex.EncodeToString(raw[i*4:i*4+4]))
		rows = append(rows, fmt.Sprintf(`{"id":%d,"v":%d.%d}`, r.Intn(1e6), r.Intn(1e4), r.Intn(1e4)))
	}
	return []struct {
		name, text string
		perByte    float64
	}{
		{"say hi", "say hi", 0.34},
		{"JSON with numbers", "[" + strings.Join(rows, ",") + "]", 0.70},
		{"hex words", strings.Join(words, " "), 0.88},
		{"base64", base64.StdEncoding.EncodeToString(raw), 0.81},
		{"Chinese", strings.Repeat("今天的天气很好我们去公园散步吧", 80), 0.36},
		{"English", strings.Repeat("The quick brown fox jumps over the lazy dog. ", 40), 0.23},
	}
}

// chatTemplate is what OpenAI's public chat template adds to one message.
const chatTemplate = 68

func TestDenseTextIsNotBilledAboveTheMaximum(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, p := range densePrompts() {
			t.Run(p.name, func(t *testing.T) {
				up := startBillingUpstream(t)
				srv := newMaxGateway(t, up, maxOptions{})
				real := int(math.Ceil(float64(len(p.text))*p.perByte)) + chatTemplate
				up.promptTokens.Store(int64(real))
				// Room for the prompt at its real size and 40 output tokens at the
				// estimate: enough for the check by the estimate.
				req := models.ChatCompletionRequest{}
				if err := json.Unmarshal([]byte(maxBody("gpt-cheap", p.text, `,"max_tokens":40`, false)), &req); err != nil {
					t.Fatal(err)
				}
				allowed := float64(ownKeyEstimate(&req)) / 1e6
				w := maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", p.text, `,"max_tokens":40`, stream), maxCostHdr, usdHeader(allowed))
				t.Logf("HTTP %d, maximum $%.6f, billed $%.6f (%.2fx)", w.Code, allowed, up.usd, up.usd/allowed)
				if up.usd > allowed {
					t.Errorf("billed $%.6f, above the maximum of $%.6f", up.usd, allowed)
				}
			})
		}
	})
}

func TestAFallbackStaysUnderTheMaximum(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct {
			name     string
			from, to string
			maximum  float64
			limit    int      // of the caller
			want     []string // the calls that are sent; -1 for a limit that is only lower
			lower    bool
		}{
			{"a dearer model gets a lower limit", "gpt-cheap", "gpt-dear", 0.02, 2_000, []string{"gpt-cheap 2000", "gpt-dear"}, true},
			{"a dearer model that cannot fit is skipped", "gpt-cheap", "gpt-dear", 0.0080, 1_000, []string{"gpt-cheap 1000"}, false},
			{"a cheaper model gets the caller's limit back", "gpt-dear", "gpt-cheap", 0.02, 2_000, []string{"gpt-dear", "gpt-cheap 2000"}, true},
		} {
			t.Run(tc.name, func(t *testing.T) {
				up := startBillingUpstream(t)
				up.fail.Store(tc.from, http.StatusTooManyRequests)
				srv := newMaxGateway(t, up, maxOptions{fallbacks: map[string][]string{tc.from: {tc.to}}})
				w := maxCall(srv, "/v1/chat/completions", maxBody(tc.from, "hi", fmt.Sprintf(`,"max_tokens":%d`, tc.limit), stream), maxCostHdr, usdHeader(tc.maximum))
				got := up.calls()
				t.Logf("HTTP %d, sent %v, billed $%.6f, maximum $%.6f", w.Code, got, up.usd, tc.maximum)
				if up.usd > tc.maximum {
					t.Errorf("billed $%.6f, above the maximum", up.usd)
				}
				if len(got) != len(tc.want) {
					t.Fatalf("sent %v, want %v", got, tc.want)
				}
				for i := range got {
					if !strings.HasPrefix(got[i], tc.want[i]) {
						t.Errorf("attempt %d sent %q, want %q", i+1, got[i], tc.want[i])
					}
				}
			})
		}
	})
}

// An attempt that ended with a status costs nothing, so its retry gets the
// caller's limit. One that ended without an answer can have cost its most.
func TestARetryCountsAnAttemptWithoutAnAnswer(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct {
			status int
			whole  bool // the retry may spend the whole maximum
		}{{http.StatusTooManyRequests, true}, {http.StatusBadGateway, true}, {hangUp, false}} {
			t.Run(fmt.Sprint(tc.status), func(t *testing.T) {
				up := startBillingUpstream(t)
				up.fail.Store("gpt-cheap", tc.status)
				srv := newMaxGateway(t, up, maxOptions{retries: 1})
				maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", "hi", `,"max_tokens":2000`, stream), maxCostHdr, "0.013")
				got := up.calls()
				t.Logf("sent %v", got)
				if len(got) != 2 {
					t.Fatalf("sent %v, want a retry", got)
				}
				if whole := got[1] == "gpt-cheap 2000"; whole != tc.whole {
					t.Errorf("the retry was sent as %q, want the caller's limit %v", got[1], tc.whole)
				}
			})
		}
	})
}

// maxRunGateway is a gateway with runs in Redis, and what the run holds and spent.
func maxRunGateway(t *testing.T, up *billingUpstream, o maxOptions) (*Server, func(run string) redisstate.AgentBudgetState) {
	prefix := fmt.Sprintf("test:call-maximum:%s:%d:", t.Name(), time.Now().UnixNano())
	o.store = redisstate.NewAgentBudgetStore(r7AgentRedis(t, prefix), prefix)
	return newMaxGateway(t, up, o), func(run string) redisstate.AgentBudgetState {
		t.Helper()
		st, err := o.store.Peek(context.Background(), maxOrg, run)
		if err != nil {
			t.Fatal(err)
		}
		return st
	}
}

// Calls of one run at the same time never spend more than its limit.
func TestParallelCallsStayUnderTheLimitOfTheirRun(t *testing.T) {
	const limit = 0.05
	up := startBillingUpstream(t)
	srv, run := maxRunGateway(t, up, maxOptions{})
	var wg sync.WaitGroup
	var served atomic.Int32
	for i := range 40 {
		wg.Go(func() {
			w := maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", "say hi", `,"max_tokens":2000`, i%2 == 0), "x-agentcc-run-id", "many", "x-agentcc-budget-usd", usdHeader(limit))
			if w.Code == http.StatusOK {
				served.Add(1)
			}
		})
	}
	wg.Wait()
	st := run("many")
	t.Logf("%d of 40 served, billed $%.6f, run %+v", served.Load(), up.usd, st)
	if served.Load() == 0 || up.usd > limit || st.HeldMicros != 0 {
		t.Errorf("%d served, billed $%.6f of $%.2f, %d still held", served.Load(), up.usd, limit, st.HeldMicros)
	}
}

// A further attempt in a run takes its own hold there. It is sent with a lower
// limit when the run has less room, and not at all when it has too little: the
// caller then gets the first error.
func TestAFurtherAttemptTakesItsOwnHoldOnTheRun(t *testing.T) {
	const most = 8_590 // the most that one attempt can cost, in micros, less a few
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct {
			name   string
			budget float64
			status int
			sent   int // attempts
			whole  bool
		}{
			{"no answer, room for both", 0.04, hangUp, 2, true},
			{"no answer, less room", 0.013, hangUp, 2, false},
			{"no answer, no room", 0.0095, hangUp, 1, false},
			{"a status, no room for two", 0.0095, http.StatusBadGateway, 2, true},
		} {
			t.Run(tc.name, func(t *testing.T) {
				up := startBillingUpstream(t)
				up.fail.Store("gpt-cheap", tc.status)
				srv, run := maxRunGateway(t, up, maxOptions{retries: 1})
				w := maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", "hi", `,"max_tokens":2000`, stream), "x-agentcc-run-id", "r", "x-agentcc-budget-usd", usdHeader(tc.budget))
				got, st := up.calls(), run("r")
				t.Logf("HTTP %d, sent %v, run %+v", w.Code, got, st)
				if len(got) != tc.sent || (tc.sent == 2 && (got[1] == "gpt-cheap 2000") != tc.whole) {
					t.Errorf("sent %v, want %d attempts, the last with the caller's limit %v", got, tc.sent, tc.whole)
				}
				if w.Code == http.StatusPaymentRequired {
					t.Errorf("the caller got %s, want the provider's error", w.Body)
				}
				if st.HeldMicros != 0 || st.SpentMicros > st.LimitMicros {
					t.Errorf("run %+v, want nothing held and at most the limit spent", st)
				}
				if want := int64(most); tc.status == hangUp && st.SpentMicros < want {
					t.Errorf("the run counts %d micros for %d attempts without an answer, want at least %d", st.SpentMicros, tc.sent, want)
				}
				if tc.status != hangUp && st.SpentMicros != 0 {
					t.Errorf("the run counts %d micros for attempts that ended with a status, want 0", st.SpentMicros)
				}
			})
		}
	})
}

// A scheduled call runs later from its body. A maximum there holds then; one in a
// header would be dropped, so the call is refused before it is stored.
func TestAScheduledCallKeepsItsMaximum(t *testing.T) {
	up := startBillingUpstream(t)
	srv := newMaxGateway(t, up, maxOptions{})
	chat := maxBody("gpt-cheap", "hi", "", false)
	inBody := maxBody("gpt-cheap", "hi", `,"metadata":{"agent":{"max_cost_usd":"0.005"}}`, false)
	for _, tc := range []struct {
		name, body string
		headers    []string
		want       int
	}{
		{"in a header", chat, []string{maxCostHdr, "0.05"}, http.StatusPaymentRequired},
		{"in a header of a run", chat, []string{"x-agentcc-budget-usd", "0.05"}, http.StatusPaymentRequired},
		{"in the body", inBody, nil, http.StatusCreated},
		{"no maximum", chat, nil, http.StatusCreated},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := maxCall(srv, "/v1/scheduled", `{"delay":"1h","request":`+tc.body+`}`, tc.headers...)
			if w.Code != tc.want {
				t.Fatalf("HTTP %d, want %d: %.200s", w.Code, tc.want, w.Body)
			}
			if refused := tc.want == http.StatusPaymentRequired; refused && (errorCode(t, w) != "call_cap_unenforceable" || !strings.Contains(w.Body.String(), "metadata.agent: max_cost_usd")) {
				t.Errorf("body %s, want call_cap_unenforceable and the field of the body", w.Body)
			}
		})
	}
	if pending := srv.handlers.scheduledStore.CountPendingByOrg(""); pending != 2 {
		t.Errorf("%d jobs stored, want the 2 that were accepted", pending)
	}
}

// The maximum in the body of a scheduled call holds when the call runs.
func TestAScheduledCallRunsUnderItsMaximum(t *testing.T) {
	up := startBillingUpstream(t)
	srv := newMaxGateway(t, up, maxOptions{})
	for _, maximum := range []string{"0.0000001", "0.005"} {
		body := maxBody("gpt-cheap", "hi", `,"max_tokens":2000,"metadata":{"agent":{"max_cost_usd":"`+maximum+`"}}`, false)
		w := maxCall(srv, "/v1/scheduled", fmt.Sprintf(`{"scheduled_at":%q,"request":%s}`, time.Now().Add(time.Second).Format(time.RFC3339Nano), body))
		if w.Code != http.StatusCreated {
			t.Fatalf("HTTP %d: %s", w.Code, w.Body)
		}
	}
	for i := 0; i < 1000 && srv.handlers.scheduledStore.CountPendingByOrg("") > 0; i++ {
		time.Sleep(10 * time.Millisecond)
	}
	for i := 0; i < 500 && len(up.calls()) == 0; i++ {
		time.Sleep(10 * time.Millisecond)
	}
	var limit int
	got := up.calls()
	if len(got) == 1 {
		_, _ = fmt.Sscanf(got[0], "gpt-cheap %d", &limit)
	}
	if limit < 256 || limit >= 1250 { // $0.005 pays for 1,250 tokens and no prompt
		t.Errorf("sent %v, want one call with the limit that $0.005 pays for", got)
	}
}

// An async job runs outside the check of a cost limit, so a call with one is
// refused before it is queued.
func TestAnAsyncCallWithAMaximumIsRefused(t *testing.T) {
	for _, tc := range []struct {
		name, extra string
		headers     []string
		want        int
	}{
		{"in a header", "", []string{maxCostHdr, "0.05"}, http.StatusPaymentRequired},
		{"in the body", `,"metadata":{"agent":{"max_cost_usd":"0.05"}}`, nil, http.StatusPaymentRequired},
		{"a budget for the call", "", []string{"x-agentcc-budget-usd", "0.05"}, http.StatusPaymentRequired},
		{"no maximum", "", nil, http.StatusAccepted},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := startBillingUpstream(t)
			srv := newMaxGateway(t, up, maxOptions{})
			w := maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", "hi", `,"max_tokens":2000`+tc.extra, false), append(tc.headers, "x-agentcc-async", "true")...)
			if w.Code != tc.want {
				t.Fatalf("HTTP %d, want %d: %s", w.Code, tc.want, w.Body)
			}
			if tc.want == http.StatusPaymentRequired {
				if errorCode(t, w) != "call_cap_unenforceable" || !strings.Contains(w.Body.String(), "Async calls don't support a cost limit") {
					t.Errorf("body %s, want call_cap_unenforceable and the reason", w.Body)
				}
				return
			}
			for i := 0; i < 500 && len(up.calls()) == 0; i++ {
				time.Sleep(10 * time.Millisecond)
			}
			if got := up.calls(); len(got) != 1 || got[0] != "gpt-cheap 2000" {
				t.Errorf("sent %v, want the job with the caller's limit", got)
			}
		})
	}
}

// ownKeyEstimate is the gateway's estimate of req on gpt-cheap, in micros: the
// lowest maximum that a check by the estimate lets through.
func ownKeyEstimate(req *models.ChatCompletionRequest) int64 {
	price := maxPrice["gpt-cheap"]
	card := models.PriceCard{Prompt: price[0] / 1e6, Completion: price[1] / 1e6, OwnKey: true}
	return billing.EstimateWorstCaseMicros(req, card, 0, 4096)
}
