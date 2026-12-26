package modeldb

import (
	"encoding/json"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

var (
	lastSecondOf2026 = time.Date(2026, 12, 31, 23, 59, 59, 0, time.UTC)
	firstInstantOf27 = time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC)
)

// scheduledFlashKeys are the nine keys price_schedule.json dates.
var scheduledFlashKeys = []string{
	"gemini/gemini-3.6-flash", "vertex_ai/gemini-3.6-flash", "gemini-3.6-flash",
	"gemini/gemini-3.7-flash", "vertex_ai/gemini-3.7-flash", "gemini-3.7-flash",
	"gemini/gemini-3.8-flash", "vertex_ai/gemini-3.8-flash", "gemini-3.8-flash",
}

type flashRates struct{ in, out, read, reasoning, batchIn, batchOut, batchRead float64 }

var (
	flashRates2026 = flashRates{7.5e-07, 3.75e-06, 7.5e-08, 3.75e-06, 3.75e-07, 1.875e-06, 3.75e-08}
	flashRates2027 = flashRates{1.5e-06, 7.5e-06, 1.5e-07, 7.5e-06, 7.5e-07, 3.75e-06, 7.5e-08}
)

// pricingClockAt fixes the pricing clock at at for the rest of the test.
func pricingClockAt(t *testing.T, at time.Time) {
	t.Helper()
	t.Cleanup(SetPricingClock(func() time.Time { return at }))
}

// checkTokenRates fails unless p carries r's input, output, cache-read,
// batch and reasoning prices.
func checkTokenRates(t *testing.T, what string, p PricingInfo, r flashRates) {
	t.Helper()
	got := flashRates{p.InputPerToken, p.OutputPerToken, p.CachedInputPerToken, p.ReasoningPerToken(), p.BatchInputPerToken, p.BatchOutputPerToken, r.batchRead}
	if got != r {
		t.Errorf("%s: rates = %+v, want %+v", what, got, r)
	}
}

func TestPriceScheduleEmbeddedRows(t *testing.T) {
	if len(priceSchedule) != len(scheduledFlashKeys) {
		t.Fatalf("schedule has %d keys, want %d", len(priceSchedule), len(scheduledFlashKeys))
	}
	for _, key := range scheduledFlashKeys {
		rows := priceSchedule[key]
		want := []scheduleRow{
			{time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC), 7.5e-07, 3.75e-06, 7.5e-08, 3.75e-06, 3.75e-07, 1.875e-06, 3.75e-08},
			{firstInstantOf27, 1.5e-06, 7.5e-06, 1.5e-07, 7.5e-06, 7.5e-07, 3.75e-06, 7.5e-08},
		}
		if len(rows) != 2 || !rows[0].From.Equal(want[0].From) || !rows[1].From.Equal(want[1].From) {
			t.Fatalf("%s rows = %+v", key, rows)
		}
		for i := range rows {
			rows[i].From = want[i].From
		}
		if !reflect.DeepEqual(rows, want) {
			t.Errorf("%s rows = %+v, want %+v", key, rows, want)
		}
	}
}

const goodScheduleRow = `"input_cost_per_token": 1e-06, "output_cost_per_token": 2e-06,
	"cache_read_input_token_cost": 1e-07, "output_cost_per_reasoning_token": 2e-06,
	"input_cost_per_token_batches": 5e-07, "output_cost_per_token_batches": 1e-06,
	"cache_read_input_token_cost_batches": 5e-08`

func scheduleDoc(rows string) string {
	return `{"_about": "x", "models": {"m": [` + rows + `]}}`
}

func TestPriceScheduleValidator(t *testing.T) {
	good := scheduleDoc(`{"from": "2026-01-01T00:00:00Z", ` + goodScheduleRow + `}, {"from": "2027-01-01T00:00:00Z", ` + goodScheduleRow + `}`)
	if s, err := parsePriceSchedule([]byte(good)); err != nil || len(s["m"]) != 2 {
		t.Fatalf("a good file: %v, %v", s, err)
	}
	if _, err := parsePriceSchedule(priceScheduleData); err != nil {
		t.Fatalf("the embedded file: %v", err)
	}
	row := func(from, fields string) string { return `{"from": "` + from + `", ` + fields + `}` }
	without := func(field string) string {
		var kept []string
		for _, line := range strings.Split(goodScheduleRow, ",") {
			if !strings.Contains(line, `"`+field+`"`) {
				kept = append(kept, line)
			}
		}
		return strings.Join(kept, ",")
	}
	with := func(field, value string) string { return without(field) + `, "` + field + `": ` + value }
	for name, doc := range map[string]string{
		"not json":                   `{`,
		"unknown top-level field":    `{"_about": "x", "models": {}, "extra": 1}`,
		"unknown row field":          scheduleDoc(row("2026-01-01T00:00:00Z", goodScheduleRow+`, "input_cost_per_token_flex": 1e-07`)),
		"missing reasoning":          scheduleDoc(row("2026-01-01T00:00:00Z", without("output_cost_per_reasoning_token"))),
		"missing batch cache read":   scheduleDoc(row("2026-01-01T00:00:00Z", without("cache_read_input_token_cost_batches"))),
		"zero input":                 scheduleDoc(row("2026-01-01T00:00:00Z", with("input_cost_per_token", "0"))),
		"negative output":            scheduleDoc(row("2026-01-01T00:00:00Z", with("output_cost_per_token", "-1e-06"))),
		"null cache read":            scheduleDoc(row("2026-01-01T00:00:00Z", with("cache_read_input_token_cost", "null"))),
		"overflowing value":          scheduleDoc(row("2026-01-01T00:00:00Z", with("input_cost_per_token_batches", "1e999"))),
		"string value":               scheduleDoc(row("2026-01-01T00:00:00Z", with("output_cost_per_token_batches", `"1e-06"`))),
		"no models":                  `{"_about": "x", "models": {}}`,
		"a key with no rows":         `{"_about": "x", "models": {"m": []}}`,
		"an empty key":               `{"_about": "x", "models": {"": [` + row("2026-01-01T00:00:00Z", goodScheduleRow) + `]}}`,
		"missing from":               scheduleDoc(`{` + goodScheduleRow + `}`),
		"date-only from":             scheduleDoc(row("2026-01-01", goodScheduleRow)),
		"rows out of order":          scheduleDoc(row("2027-01-01T00:00:00Z", goodScheduleRow) + `, ` + row("2026-01-01T00:00:00Z", goodScheduleRow)),
		"two rows from one instant":  scheduleDoc(row("2026-01-01T00:00:00Z", goodScheduleRow) + `, ` + row("2026-01-01T00:00:00Z", goodScheduleRow)),
		"first row after 2026-01-01": scheduleDoc(row("2026-01-01T00:00:01Z", goodScheduleRow)),
		"trailing data":              good + ` {}`,
	} {
		if _, err := parsePriceSchedule([]byte(doc)); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	// JSON cannot spell a non-finite number, so the finite check is reached
	// only through the row checker itself.
	for _, bad := range []float64{0, -1, posInf(), negInf(), nan()} {
		if checkScheduleRate("m", 0, "input_cost_per_token", &bad) == nil {
			t.Errorf("rate %v accepted", bad)
		}
	}
}

func posInf() float64 { f := 1e308; return f * 10 }
func negInf() float64 { return -posInf() }
func nan() float64    { z := posInf(); return z - z }

// The schedule's 2026 row is today's table: the change moves no 2026 bill.
// The reasoning and batch cache-read prices are read from the raw entries,
// since PricingInfo carries neither.
func TestPriceSchedule2026RowMatchesBundledTable(t *testing.T) {
	var raw map[string]map[string]any
	if err := json.Unmarshal(liteLLMData, &raw); err != nil {
		t.Fatal(err)
	}
	for _, key := range scheduledFlashKeys {
		entry := raw[key]
		if entry == nil {
			t.Fatalf("litellm.json has no %s", key)
		}
		rows := priceSchedule[key]
		if len(rows) == 0 {
			t.Fatalf("schedule has no %s", key)
		}
		r := rows[0]
		for field, want := range map[string]float64{
			"input_cost_per_token":                r.Input,
			"output_cost_per_token":               r.Output,
			"cache_read_input_token_cost":         r.CacheRead,
			"output_cost_per_reasoning_token":     r.Reasoning,
			"input_cost_per_token_batches":        r.BatchInput,
			"output_cost_per_token_batches":       r.BatchOutput,
			"cache_read_input_token_cost_batches": r.BatchCacheRead,
		} {
			if got, ok := entry[field].(float64); !ok || got != want {
				t.Errorf("%s %s: litellm.json %v, 2026 row %v", key, field, entry[field], want)
			}
		}
	}
}

func TestPricingAtTakesTheRowInForce(t *testing.T) {
	db := New(BundledModels, nil)
	for _, key := range scheduledFlashKeys {
		checkTokenRates(t, key+" at 2026's last second", db.pricingAt(key, lastSecondOf2026), flashRates2026)
		checkTokenRates(t, key+" at 2027's first instant", db.pricingAt(key, firstInstantOf27), flashRates2027)
		checkTokenRates(t, key+" in mid 2027", db.pricingAt(key, firstInstantOf27.AddDate(0, 6, 0)), flashRates2027)
	}
	// Before the first row the table's own price stands.
	before := time.Date(2025, 6, 1, 0, 0, 0, 0, time.UTC)
	if got := db.pricingAt("gemini/gemini-3.7-flash", before); !reflect.DeepEqual(got, db.models["gemini/gemini-3.7-flash"].Pricing) {
		t.Errorf("before the first row = %+v", got)
	}
	// An id the schedule does not name is the table's, at any instant.
	for _, key := range []string{"github_copilot/gemini-3.7-flash", "aihubmix/gemini-3.7-flash", "gemini/gemini-3.8-flash-tts", "gemini-3.8-flash-cyber", "gpt-4o"} {
		if got := db.pricingAt(key, firstInstantOf27); !reflect.DeepEqual(got, db.models[key].Pricing) {
			t.Errorf("unscheduled %s at 2027 = %+v, want the table's %+v", key, got, db.models[key].Pricing)
		}
	}
}

// withoutScheduledRates is p with the prices the schedule sets cleared.
func withoutScheduledRates(p PricingInfo) PricingInfo {
	p.InputPerToken, p.OutputPerToken, p.CachedInputPerToken = 0, 0, 0
	p.BatchInputPerToken, p.BatchOutputPerToken = 0, 0
	p.cachedInputSet, p.reasoningRate = false, 0
	return p
}

// Dating a scheduled id changes only the scheduled prices: every other field
// of its pricing and of its price card is the same at both instants, and the
// card's extended prices (cache write, request, image...) are the stored
// entry's, not dropped because the dated token prices no longer match the
// bundled base.
func TestDatingKeepsEveryUnscheduledField(t *testing.T) {
	db := New(BundledModels, nil)
	for _, key := range scheduledFlashKeys {
		at26, at27 := db.pricingAt(key, lastSecondOf2026), db.pricingAt(key, firstInstantOf27)
		if !reflect.DeepEqual(withoutScheduledRates(at26), withoutScheduledRates(at27)) ||
			!reflect.DeepEqual(withoutScheduledRates(at27), withoutScheduledRates(db.models[key].Pricing)) {
			t.Errorf("%s: unscheduled pricing fields moved:\n2026 %+v\n2027 %+v", key, at26, at27)
		}
		stored := db.models[key]
		dated := db.datedInfo(stored, firstInstantOf27)
		if ext := extFor(dated); ext != extFor(stored) {
			t.Errorf("%s: the dated entry's extended prices %+v, the stored entry's %+v", key, ext, extFor(stored))
		}
		card26, ok26 := db.PricesAt("", key, lastSecondOf2026)
		card27, ok27 := db.PricesAt("", key, firstInstantOf27)
		if !ok26 || !ok27 {
			t.Fatalf("%s: no prices", key)
		}
		for _, c := range []*Prices{&card26, &card27} {
			c.Card.Prompt, c.Card.Completion, c.Card.CacheRead, c.Card.Reasoning = 0, 0, 0, 0
		}
		if !reflect.DeepEqual(card26, card27) {
			t.Errorf("%s: unscheduled card fields moved:\n2026 %+v\n2027 %+v", key, card26, card27)
		}
	}
}

func TestAccessorsDateScheduledIDsAtNow(t *testing.T) {
	db := New(BundledModels, nil)
	const key = "gemini/gemini-3.7-flash"
	stored := *db.models[key]
	for _, tc := range []struct {
		name string
		at   time.Time
		want flashRates
	}{{"2026", lastSecondOf2026, flashRates2026}, {"2027", firstInstantOf27, flashRates2027}} {
		t.Run(tc.name, func(t *testing.T) {
			pricingClockAt(t, tc.at)
			for _, id := range scheduledFlashKeys {
				m, ok := db.Get(id)
				if !ok {
					t.Fatalf("Get(%s) missing", id)
				}
				checkTokenRates(t, "Get "+id, m.Pricing, tc.want)
				p, ok := db.GetPricing(id)
				if !ok {
					t.Fatalf("GetPricing(%s) missing", id)
				}
				checkTokenRates(t, "GetPricing "+id, *p, tc.want)
				prices, ok := db.Prices("", id)
				if !ok || prices.Card.Prompt != tc.want.in || prices.Card.Completion != tc.want.out ||
					prices.Card.CacheRead != tc.want.read || prices.Card.Reasoning != tc.want.reasoning {
					t.Errorf("Prices(%s) = %+v", id, prices.Card)
				}
				in, out := 1000, 100
				wantCost := float64(in)*tc.want.in + float64(out)*tc.want.out
				if c, ok := db.CalculateCost(id, in, out, CostOptions{}); !ok || !closeTo(c, wantCost) {
					t.Errorf("CalculateCost(%s) = %v, want %v", id, c, wantCost)
				}
				if c, ok := db.CalculateProviderCost(id, ownProvider(id), "", in, out, CostOptions{}); !ok || !closeTo(c, wantCost) {
					t.Errorf("CalculateProviderCost(%s) = %v, want %v", id, c, wantCost)
				}
			}
			// Gemini's own entry, as the provider serves it.
			if prices, ok := db.Prices("gemini", "gemini-3.7-flash"); !ok || prices.ID != key || prices.Card.Prompt != tc.want.in {
				t.Errorf("Prices(gemini, gemini-3.7-flash) = %+v", prices)
			}
			if prices, ok := db.Prices("vertex", "gemini-3.7-flash"); !ok || prices.Card.Prompt != tc.want.in {
				t.Errorf("Prices(vertex, gemini-3.7-flash) = %+v", prices)
			}
			if m, ok := db.ForProvider("vertex", "gemini-3.7-flash"); !ok || m.Pricing.InputPerToken != tc.want.in {
				t.Errorf("ForProvider(vertex, gemini-3.7-flash) = %+v", m)
			}
			listed := func(what string, list []*ModelInfo) {
				t.Helper()
				for _, m := range list {
					if m.ID == key {
						checkTokenRates(t, what, m.Pricing, tc.want)
						return
					}
				}
				t.Errorf("%s does not list %s", what, key)
			}
			listed("List", db.List())
			listed("ListByProvider", db.ListByProvider("gemini"))
			listed("ListByMode", db.ListByMode(ModeChat))
		})
	}
	if !reflect.DeepEqual(*db.models[key], stored) {
		t.Errorf("the stored entry changed: %+v, was %+v", *db.models[key], stored)
	}
	for _, m := range db.byProvider["gemini"] {
		if m != db.models[m.ID] {
			t.Errorf("the provider index holds a copy of %s, not the stored entry", m.ID)
		}
	}
}

// An At accessor reads the instant it is given, never the clock.
func TestAtAccessorsIgnoreTheClock(t *testing.T) {
	db := New(BundledModels, nil)
	pricingClockAt(t, firstInstantOf27)
	for _, id := range scheduledFlashKeys {
		p, ok := db.GetPricingAt(id, lastSecondOf2026)
		if !ok {
			t.Fatalf("GetPricingAt(%s) missing", id)
		}
		checkTokenRates(t, "GetPricingAt "+id, *p, flashRates2026)
		if prices, ok := db.PricesAt("", id, lastSecondOf2026); !ok || prices.Card.Prompt != flashRates2026.in || prices.Card.Reasoning != flashRates2026.reasoning {
			t.Errorf("PricesAt(%s) = %+v", id, prices.Card)
		}
		want := 1000*flashRates2026.in + 100*flashRates2026.out
		if c, ok := db.CalculateProviderCostAt(id, ownProvider(id), "", 1000, 100, CostOptions{}, lastSecondOf2026); !ok || !closeTo(c, want) {
			t.Errorf("CalculateProviderCostAt(%s) = %v, want %v", id, c, want)
		}
	}
	if prices, ok := db.PricesAt("gemini", "gemini-3.7-flash", lastSecondOf2026); !ok || prices.Card.Prompt != flashRates2026.in {
		t.Errorf("PricesAt(gemini, gemini-3.7-flash) = %+v", prices.Card)
	}
	// The vendor-prefixed name falls back to the bare one on the same instant.
	if prices, ok := db.PricesAt("gemini", "google/gemini-3.7-flash", lastSecondOf2026); !ok || prices.Card.Prompt != flashRates2026.in {
		t.Errorf("PricesAt(gemini, google/gemini-3.7-flash) = %+v", prices.Card)
	}
}

func TestUnscheduledIDIsTheStoredEntry(t *testing.T) {
	db := New(BundledModels, nil)
	pricingClockAt(t, firstInstantOf27)
	for _, id := range []string{"github_copilot/gemini-3.7-flash", "gpt-4o", "gemini/gemini-3.8-flash-tts"} {
		m, ok := db.Get(id)
		if !ok || m != db.models[id] {
			t.Errorf("Get(%s) is not the stored entry", id)
		}
	}
}

func closeTo(a, b float64) bool {
	d := a - b
	if d < 0 {
		d = -d
	}
	return d <= 1e-12
}

func flashOverride(p PricingOverride) map[string]ModelOverride {
	return map[string]ModelOverride{"gemini/gemini-3.7-flash": {Pricing: &p}}
}

// A config override is laid over the row field by field: the fields it sets
// win at every instant, the others follow the schedule.
func TestOverridesLayerOverTheRow(t *testing.T) {
	cached, input, output := 2e-08, 9e-07, 8e-06
	const key = "gemini/gemini-3.7-flash"
	for _, tc := range []struct {
		name       string
		ov         map[string]ModelOverride
		want26     flashRates
		want27     flashRates
		reasonsRow bool // the card's reasoning price is the row's
	}{
		{"cached only", flashOverride(PricingOverride{CachedInputPerToken: &cached}),
			flashRates{7.5e-07, 3.75e-06, cached, 3.75e-06, 3.75e-07, 1.875e-06, 3.75e-08},
			flashRates{1.5e-06, 7.5e-06, cached, 7.5e-06, 7.5e-07, 3.75e-06, 7.5e-08}, true},
		{"empty pricing", flashOverride(PricingOverride{}), flashRates2026, flashRates2027, true},
		{"input only", flashOverride(PricingOverride{InputPerToken: &input}),
			flashRates{input, 3.75e-06, 7.5e-08, 3.75e-06, 3.75e-07, 1.875e-06, 3.75e-08},
			flashRates{input, 7.5e-06, 1.5e-07, 7.5e-06, 7.5e-07, 3.75e-06, 7.5e-08}, true},
		// An operator's output price prices reasoning tokens too, as it does
		// today: the row's reasoning price is not laid over it.
		{"output only", flashOverride(PricingOverride{OutputPerToken: &output}),
			flashRates{7.5e-07, output, 7.5e-08, 0, 3.75e-07, 1.875e-06, 3.75e-08},
			flashRates{1.5e-06, output, 1.5e-07, 0, 7.5e-07, 3.75e-06, 7.5e-08}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			db := New(BundledModels, tc.ov)
			checkTokenRates(t, "2026", db.pricingAt(key, lastSecondOf2026), tc.want26)
			checkTokenRates(t, "2027", db.pricingAt(key, firstInstantOf27), tc.want27)
			p, _ := db.PricesAt("gemini", "gemini-3.7-flash", firstInstantOf27)
			if tc.reasonsRow && p.Card.Reasoning != flashRates2027.reasoning {
				t.Errorf("card reasoning = %v, want the row's", p.Card.Reasoning)
			}
			if !tc.reasonsRow && p.Card.Reasoning != 0 {
				t.Errorf("card reasoning = %v, want none (output tokens at the override)", p.Card.Reasoning)
			}
		})
	}
	// pricing: {} is no override at all.
	plain, empty := New(BundledModels, nil), New(BundledModels, flashOverride(PricingOverride{}))
	for _, at := range []time.Time{lastSecondOf2026, firstInstantOf27} {
		if a, b := plain.pricingAt(key, at), empty.pricingAt(key, at); !reflect.DeepEqual(a, b) {
			t.Errorf("pricing: {} at %v = %+v, without it %+v", at, b, a)
		}
	}
	// An override carried by an input entry from an earlier build never
	// applies to a rebuild without it.
	rebuilt := New(map[string]*ModelInfo{key: New(BundledModels, flashOverride(PricingOverride{CachedInputPerToken: &cached})).models[key]}, nil)
	if got := rebuilt.pricingAt(key, firstInstantOf27); got.CachedInputPerToken != flashRates2027.read {
		t.Errorf("a stale override applied: cache read %v", got.CachedInputPerToken)
	}
}

// A rebuild from a refreshed or synced base keeps the schedule: the row wins
// over a base price that moved.
func TestScheduleSurvivesRefreshAndSync(t *testing.T) {
	const key = "gemini/gemini-3.7-flash"
	moved := func() map[string]*ModelInfo {
		m := *BundledModels[key]
		m.Pricing.InputPerToken, m.Pricing.OutputPerToken = 9e-07, 9e-06
		return map[string]*ModelInfo{key: &m}
	}
	check := func(t *testing.T, what string, db *ModelDB) {
		t.Helper()
		for _, tc := range []struct {
			at   time.Time
			want flashRates
		}{{lastSecondOf2026, flashRates2026}, {firstInstantOf27, flashRates2027}} {
			pricingClockAt(t, tc.at)
			want := 1000*tc.want.in + 100*tc.want.out
			if c, ok := db.CalculateCost(key, 1000, 100, CostOptions{}); !ok || !closeTo(c, want) {
				t.Errorf("%s at %v: cost %v, want %v", what, tc.at, c, want)
			}
		}
	}

	t.Run("sync", func(t *testing.T) {
		var target atomic.Pointer[ModelDB]
		c := NewCatalogue(&target, nil)
		c.Overlay(moved(), "https://catalogue.test/litellm.json")
		if target.Load().models[key].Pricing.InputPerToken != 9e-07 {
			t.Fatal("fixture: the sync did not move the base price")
		}
		check(t, "after a sync", target.Load())
		c.SetOverrides(map[string]ModelOverride{"gpt-4o": {}})
		check(t, "after a config reload", target.Load())
	})

	t.Run("refresh", func(t *testing.T) {
		t.Cleanup(ResetRuntimeModels)
		var raw map[string]json.RawMessage
		if err := json.Unmarshal(liteLLMData, &raw); err != nil {
			t.Fatal(err)
		}
		raw[key] = json.RawMessage(`{"litellm_provider": "gemini", "mode": "chat", "input_cost_per_token": 9e-07, "output_cost_per_token": 9e-06}`)
		data, _ := json.Marshal(raw)
		if _, err := ApplyRuntimeLiteLLM(data, "test"); err != nil {
			t.Fatal(err)
		}
		check(t, "after a refresh", New(BaseModels(), nil))
	})
}

// ownProvider is the provider a scheduled key is billed under: its prefix, or
// gemini for the bare name. Another provider's entry is not a sourced price
// for it, and is refused.
func ownProvider(id string) string {
	if prefix, _, ok := strings.Cut(id, "/"); ok {
		return prefix
	}
	return "gemini"
}

// pricingAt is the price of the stored entry id at at: the row in force with
// the config override laid over it for a scheduled id, else the entry's own.
func (db *ModelDB) pricingAt(id string, at time.Time) PricingInfo {
	m := db.models[id]
	if m == nil {
		return PricingInfo{}
	}
	p, _ := datedPricing(m, at)
	return p
}

func TestSetPricingClockNilRestoresTheDefaultClock(t *testing.T) {
	// Neither the wall clock nor the clock sweep's 2027-01-01 (build tag
	// pricing_clock_2027) reads this.
	fixed := time.Date(2020, 1, 1, 0, 0, 0, 0, time.UTC)
	restore := SetPricingClock(func() time.Time { return fixed })
	defer restore()
	restoreNil := SetPricingClock(nil)
	defer restoreNil()
	before := defaultPricingClock()
	got := Now()
	after := defaultPricingClock()
	if got.Equal(fixed) || got.Before(before) || got.After(after) {
		t.Fatalf("Now() = %v after SetPricingClock(nil), want the default clock (between %v and %v)", got, before, after)
	}
}
