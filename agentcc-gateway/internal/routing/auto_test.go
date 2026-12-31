package routing

import (
	"encoding/json"
	"errors"
	"fmt"
	"math/rand"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func autoInfo(inPerM, outPerM float64, caps modeldb.CapabilityFlags) *modeldb.ModelInfo {
	return &modeldb.ModelInfo{
		Mode:            modeldb.ModeChat,
		MaxInputTokens:  200000,
		MaxOutputTokens: 32000,
		Pricing:         modeldb.PricingInfo{InputPerToken: inPerM / 1e6, OutputPerToken: outPerM / 1e6},
		Capabilities:    caps,
	}
}

var allCaps = modeldb.CapabilityFlags{FunctionCalling: true, Vision: true, ResponseSchema: true, Reasoning: true, Streaming: true}

func autoPool() []AutoCandidate {
	return []AutoCandidate{
		{Model: "vendor/nano", ProviderID: "or", Info: autoInfo(0.05, 0.2, modeldb.CapabilityFlags{})},
		{Model: "vendor/mini", ProviderID: "or", Info: autoInfo(0.3, 1.2, allCaps)},
		{Model: "vendor/mid", ProviderID: "or", Info: autoInfo(1, 4, allCaps)},
		{Model: "vendor/frontier", ProviderID: "or", Info: autoInfo(5, 25, allCaps)},
	}
}

func userMsg(text string) models.Message {
	b, _ := json.Marshal(text)
	return models.Message{Role: "user", Content: b}
}

func TestChooseAutoSimplePromptGoesEconomical(t *testing.T) {
	req := &models.ChatCompletionRequest{Messages: []models.Message{userMsg("hi, what's the capital of France?")}}
	d, err := ChooseAuto(req, autoPool(), AutoPolicy{})
	if err != nil {
		t.Fatal(err)
	}
	if d.TaskTier != "simple" || d.Model != "vendor/nano" {
		t.Fatalf("simple prompt chose %s (tier %s, complexity %d)", d.Model, d.TaskTier, d.Complexity)
	}
	if len(d.Fallbacks) != maxAutoFallbacks {
		t.Errorf("fallbacks = %v", d.Fallbacks)
	}
}

func TestChooseAutoComplexPromptGoesFrontier(t *testing.T) {
	long := strings.Repeat("Analyze and compare these designs step by step, then prove which one is correct. ", 120)
	req := &models.ChatCompletionRequest{
		Messages: []models.Message{
			{Role: "system", Content: json.RawMessage(`"` + strings.Repeat("You are a meticulous reviewer. ", 80) + `"`)},
			userMsg(long), {Role: "assistant", Content: json.RawMessage(`"ok"`)}, userMsg(long),
		},
		Tools:          []models.Tool{{Type: "function"}, {Type: "function"}, {Type: "function"}},
		ResponseFormat: &models.ResponseFormat{Type: "json_schema"},
	}
	d, err := ChooseAuto(req, autoPool(), AutoPolicy{})
	if err != nil {
		t.Fatal(err)
	}
	if d.TaskTier != "complex" || d.Model != "vendor/frontier" {
		t.Fatalf("complex prompt chose %s (tier %s, complexity %d)", d.Model, d.TaskTier, d.Complexity)
	}
	if !contains(d.Needs, "tools") || !contains(d.Needs, "structured output") {
		t.Errorf("needs = %v", d.Needs)
	}
	if !rejected(d, "vendor/nano") {
		t.Error("a model without tool support must be rejected for a tool request")
	}
}

func TestChooseAutoPreferenceShiftsTheTier(t *testing.T) {
	req := &models.ChatCompletionRequest{Messages: []models.Message{userMsg("hello")}}
	cheap, _ := ChooseAuto(req, autoPool(), AutoPolicy{Preference: AutoPreferCost})
	quality, _ := ChooseAuto(req, autoPool(), AutoPolicy{Preference: AutoPreferQuality})
	if cheap.Model != "vendor/nano" {
		t.Errorf("cost preference chose %s", cheap.Model)
	}
	if quality.Model == "vendor/nano" {
		t.Error("quality preference should move a simple prompt off the cheapest model")
	}
}

func TestChooseAutoAppliesPriceCapsAndHealth(t *testing.T) {
	pool := autoPool()
	pool[2].Health = &ProviderHealth{CircuitState: "open"}
	req := &models.ChatCompletionRequest{Messages: []models.Message{userMsg("hello")}, Tools: []models.Tool{{Type: "function"}}}
	d, err := ChooseAuto(req, pool, AutoPolicy{MaxOutputPerMTok: 10, Preference: AutoPreferQuality})
	if err != nil {
		t.Fatal(err)
	}
	if d.Model != "vendor/mini" {
		t.Fatalf("chose %s; frontier is over the cap and mid's circuit is open", d.Model)
	}
	if !rejected(d, "vendor/frontier") || !rejected(d, "vendor/mid") {
		t.Errorf("rejections = %+v", d.Rejected)
	}
}

func TestChooseAutoRespectsContextAndOutputLimits(t *testing.T) {
	pool := autoPool()
	pool[3].Info.MaxInputTokens = 10
	max := 64000
	req := &models.ChatCompletionRequest{Messages: []models.Message{userMsg(strings.Repeat("word ", 50))}, MaxTokens: &max}
	_, err := ChooseAuto(req, pool, AutoPolicy{})
	var none *NoAutoCandidateError
	if !errors.As(err, &none) || len(none.Rejected) != 4 {
		t.Fatalf("want every model rejected (output cap 32000, frontier context 10), got %v", err)
	}
}

// A prompt is measured against a model's context at one token for four characters,
// whatever its text is.
func TestChooseAutoMeasuresEveryTextAlike(t *testing.T) {
	info := autoInfo(2.5, 10, allCaps)
	info.MaxInputTokens = 128000
	pool := []AutoCandidate{{Model: "gpt-4o", ProviderID: "openai", Info: info}}
	for name, piece := range map[string]string{
		"prose":   "word ",
		"numbers": `{"id":12345,"value":67.891},`,
		"chinese": "你好世界",
	} {
		t.Run(name, func(t *testing.T) {
			send := func(size int) error {
				req := &models.ChatCompletionRequest{Messages: []models.Message{userMsg(strings.Repeat(piece, size/len(piece)))}}
				_, err := ChooseAuto(req, pool, AutoPolicy{})
				return err
			}
			if err := send(400_000); err != nil {
				t.Errorf("400,000 bytes for a context of 128,000 tokens: %v", err)
			}
			if send(600_000) == nil {
				t.Error("600,000 bytes fit a context of 128,000 tokens")
			}
		})
	}
}

func TestChooseAutoUnknownModelsAreNotEligible(t *testing.T) {
	req := &models.ChatCompletionRequest{Messages: []models.Message{userMsg("hello")}}
	_, err := ChooseAuto(req, []AutoCandidate{{Model: "mystery", ProviderID: "x"}}, AutoPolicy{})
	if err == nil {
		t.Fatal("a model with no data must not be chosen blind")
	}
}

// The tier each common request shape lands in. A change to the complexity
// weights or the tier thresholds that moves one of these changes which model
// auto picks for that traffic.
func TestAutoTaskTierOfRealisticRequests(t *testing.T) {
	tools := func(n int) []models.Tool { return make([]models.Tool, n) }
	maxTokens := 1024
	agentTurns := []models.Message{{Role: "system", Content: json.RawMessage(`"` + strings.Repeat("You are an agent that uses tools carefully. ", 30) + `"`)}}
	for i := 0; i < 7; i++ {
		agentTurns = append(agentTurns, userMsg(strings.Repeat("look up the order status and refund policy ", 6)))
	}
	cases := []struct {
		name string
		req  *models.ChatCompletionRequest
		want string
	}{
		{"one-line question", &models.ChatCompletionRequest{Messages: []models.Message{userMsg("What's a good name for a coffee shop?")}}, "simple"},
		{"six-turn chat with a system prompt", &models.ChatCompletionRequest{Messages: []models.Message{
			{Role: "system", Content: json.RawMessage(`"` + strings.Repeat("You are a helpful assistant. ", 10) + `"`)},
			userMsg("hi"), {Role: "assistant", Content: json.RawMessage(`"hello"`)}, userMsg("explain recursion"),
			{Role: "assistant", Content: json.RawMessage(`"` + strings.Repeat("Recursion is ", 40) + `"`)}, userMsg("give an example in python"),
		}}, "standard"},
		{"structured extraction", &models.ChatCompletionRequest{
			Messages:       []models.Message{userMsg(strings.Repeat("Invoice line item text. ", 60))},
			ResponseFormat: &models.ResponseFormat{Type: "json_schema"}, MaxTokens: &maxTokens,
		}, "standard"},
		{"grounded answer over 20k characters", &models.ChatCompletionRequest{Messages: []models.Message{
			{Role: "system", Content: json.RawMessage(`"Answer only from the context."`)},
			userMsg(strings.Repeat("Context paragraph about the product. ", 540) + " Question: summarise the warranty terms."),
		}}, "complex"},
		{"analysis", &models.ChatCompletionRequest{Messages: []models.Message{
			userMsg("Analyze and compare these two architectures step by step and explain why one is better: " + strings.Repeat("design detail ", 350)),
		}}, "complex"},
		{"tool-using agent", &models.ChatCompletionRequest{Messages: agentTurns, Tools: tools(4)}, "complex"},
	}
	for _, c := range cases {
		if got := taskTier(ScoreComplexity(c.req)); got != c.want {
			t.Errorf("%s: tier %s (complexity %d), want %s", c.name, got, ScoreComplexity(c.req), c.want)
		}
	}
}

func TestIsAutoModel(t *testing.T) {
	for _, m := range []string{"auto", "agentcc/auto"} {
		if !IsAutoModel(m) {
			t.Errorf("%q should be auto", m)
		}
	}
	if IsAutoModel("openrouter/auto") {
		t.Error("openrouter/auto is OpenRouter's own router and must pass through")
	}
}

func TestChooseAutoCostSkipsPromptGuardAndSafetyClassifiers(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	promptGuard22m, ok := db.ForProvider("groq", "meta-llama/llama-prompt-guard-2-22m")
	if !ok {
		t.Fatal("expected bundled modeldb entry for groq/meta-llama/llama-prompt-guard-2-22m")
	}
	promptGuard86m, ok := db.ForProvider("groq", "meta-llama/llama-prompt-guard-2-86m")
	if !ok {
		t.Fatal("expected bundled modeldb entry for groq/meta-llama/llama-prompt-guard-2-86m")
	}

	req := &models.ChatCompletionRequest{Messages: []models.Message{userMsg("Explain TCP handshakes briefly.")}}
	pool := []AutoCandidate{
		// Bundled entries (mapped to ModeModeration by modeldb).
		{Model: "meta-llama/llama-prompt-guard-2-22m", ProviderID: "groq", Info: promptGuard22m},
		{Model: "meta-llama/llama-prompt-guard-2-86m", ProviderID: "groq", Info: promptGuard86m},
		// Even if an override or custom catalog entry marks a classifier as ModeChat,
		// ChooseAuto must still exclude it.
		{Model: "meta-llama/llama-guard-4-12b", ProviderID: "groq", Info: autoInfo(0.01, 0.01, modeldb.CapabilityFlags{})},
		{Model: "openai/gpt-oss-safeguard-20b", ProviderID: "groq", Info: autoInfo(0.02, 0.02, modeldb.CapabilityFlags{})},
		{Model: "openai/gpt-oss-20b", ProviderID: "groq", Info: autoInfo(0.10, 0.30, allCaps)},
	}

	d, err := ChooseAuto(req, pool, AutoPolicy{Preference: AutoPreferCost})
	if err != nil {
		t.Fatalf("ChooseAuto: %v", err)
	}
	if d.Model != "openai/gpt-oss-20b" {
		t.Fatalf("ChooseAuto(cost) = %q, want openai/gpt-oss-20b (ranked=%+v)", d.Model, d.Ranked)
	}
	for _, bad := range []string{
		"meta-llama/llama-prompt-guard-2-22m",
		"meta-llama/llama-prompt-guard-2-86m",
		"meta-llama/llama-guard-4-12b",
		"openai/gpt-oss-safeguard-20b",
	} {
		if !rejected(d, bad) {
			t.Errorf("expected classifier %q to be rejected; rejected=%+v", bad, d.Rejected)
		}
	}
}

func contains(xs []string, s string) bool {
	for _, x := range xs {
		if x == s {
			return true
		}
	}
	return false
}

func rejected(d *AutoDecision, model string) bool {
	for _, r := range d.Rejected {
		if r.Model == model {
			return true
		}
	}
	return false
}

// The pictures that a Gemini client's tools returned go where they can. They choose no
// model and rule none out.
func TestChooseAutoDoesNotCountAddedPictures(t *testing.T) {
	result := func(content string) *models.ChatCompletionRequest {
		return &models.ChatCompletionRequest{TranslatedFrom: "google", Messages: []models.Message{userMsg("look"), {Role: "tool", ToolCallID: "c", Content: json.RawMessage(content)}}}
	}
	plain, err := ChooseAuto(result(`"done"`), autoPool(), AutoPolicy{})
	if err != nil {
		t.Fatal(err)
	}
	picture, err := ChooseAuto(result(`[{"type":"text","text":"done"},{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo="}}]`), autoPool(), AutoPolicy{})
	if err != nil {
		t.Fatal(err)
	}
	if picture.Model != plain.Model || picture.Complexity != plain.Complexity || len(picture.Needs) != 0 || len(picture.Rejected) != len(plain.Rejected) {
		t.Errorf("%+v\nwant %+v", picture, plain)
	}
}

// A day of the vendor changes nothing in the plan. For each model of it that may be gone,
// one without a day is tried after the plan.
func TestChooseAutoEndedModels(t *testing.T) {
	req := &models.ChatCompletionRequest{Messages: []models.Message{userMsg("hi, what's the capital of France?")}}
	plan := func(pool []AutoCandidate, policy AutoPolicy) (string, string) {
		t.Helper()
		d, err := ChooseAuto(req, pool, policy)
		if err != nil {
			t.Fatal(err)
		}
		return strings.Join(append([]string{d.Model}, d.Fallbacks...), " "), strings.Join(d.More, " ")
	}
	six := append(autoPool(),
		AutoCandidate{Model: "vendor/grand", ProviderID: "or", Info: autoInfo(6, 28, allCaps)},
		AutoCandidate{Model: "vendor/giant", ProviderID: "or", Info: autoInfo(8, 30, allCaps)})
	const usual = "vendor/nano vendor/mini vendor/mid"
	for _, tc := range []struct{ ended, more string }{
		{"", ""},
		{"vendor/nano", "vendor/frontier"},
		{"vendor/mini vendor/mid", "vendor/frontier vendor/grand"},
		{"vendor/nano vendor/mini vendor/mid", "vendor/frontier vendor/grand vendor/giant"},
		{"vendor/nano vendor/frontier", "vendor/grand"},
		{"vendor/frontier", ""},
		{"vendor/nano vendor/mini vendor/mid vendor/frontier vendor/grand vendor/giant", ""},
	} {
		pool := slices.Clone(six)
		for i := range pool {
			pool[i].Ended = contains(strings.Fields(tc.ended), pool[i].Model)
		}
		if got, more := plan(pool, AutoPolicy{}); got != usual || more != tc.more {
			t.Errorf("ended %q: the plan is %q and then %q, want %q and then %q", tc.ended, got, more, usual, tc.more)
		}
	}

	// The same on many random lists: what is refused, chosen and planned is as without days.
	random := rand.New(rand.NewSource(1))
	for range 5000 {
		var with, without []AutoCandidate
		for i := range 1 + random.Intn(9) {
			c := AutoCandidate{Model: fmt.Sprintf("m%d", i), ProviderID: "or", Ended: random.Intn(2) == 0}
			if random.Intn(5) > 0 {
				c.Info = autoInfo(float64(1+random.Intn(60))/10, float64(1+random.Intn(90))/10, allCaps)
			}
			with = append(with, c)
			c.Ended = false
			without = append(without, c)
		}
		policy := AutoPolicy{Preference: []string{"", AutoPreferCost, AutoPreferQuality}[random.Intn(3)]}
		a, errA := ChooseAuto(req, with, policy)
		b, errB := ChooseAuto(req, without, policy)
		if (errA == nil) != (errB == nil) {
			t.Fatalf("refused: %v, without days: %v", errA, errB)
		}
		if errA != nil {
			continue
		}
		more := a.More
		a.More = nil
		if !reflect.DeepEqual(a, b) {
			t.Fatalf("with days %+v, without %+v", a, b)
		}
		for _, model := range more {
			if model == a.Model || contains(a.Fallbacks, model) || slices.ContainsFunc(with, func(c AutoCandidate) bool { return c.Model == model && c.Ended }) {
				t.Fatalf("%s is tried after the plan %v", model, a)
			}
		}
	}
}

// The word is in many names. Only the price table says what is of the Realtime API.
func TestChooseAutoRealtime(t *testing.T) {
	req := &models.ChatCompletionRequest{Messages: []models.Message{userMsg("hi")}}
	session := autoInfo(0.1, 0.2, allCaps)
	session.Mode = modeldb.ModeRealtime
	d, err := ChooseAuto(req, []AutoCandidate{
		{Model: "gpt-realtime-9", ProviderID: "openai", Info: session},
		{Model: "acme-realtime-support", ProviderID: "own", Info: autoInfo(1, 2, allCaps)},
	}, AutoPolicy{})
	if err != nil || d.Model != "acme-realtime-support" || len(d.Fallbacks) != 0 || !rejected(d, "gpt-realtime-9") {
		t.Errorf("chose %+v: %v", d, err)
	}
}
