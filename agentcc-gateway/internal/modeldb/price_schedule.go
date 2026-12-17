package modeldb

import (
	"bytes"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math"
	"sort"
	"sync/atomic"
	"time"
)

// priceScheduleData is the dated price file, kept apart from litellm.json,
// which the pricing refresh and the catalogue sync replace wholesale.
//
//go:embed price_schedule.json
var priceScheduleData []byte

// scheduleRow is one dated row: the per-token prices in force from From.
// BatchCacheRead is carried and checked, but nothing in the gateway bills it.
type scheduleRow struct {
	From                                    time.Time
	Input, Output, CacheRead, Reasoning     float64
	BatchInput, BatchOutput, BatchCacheRead float64
}

// scheduleFileRow is a row as the file spells it, in litellm.json's field
// names. Pointers tell a missing price from a zero one.
type scheduleFileRow struct {
	From           string   `json:"from"`
	Input          *float64 `json:"input_cost_per_token"`
	Output         *float64 `json:"output_cost_per_token"`
	CacheRead      *float64 `json:"cache_read_input_token_cost"`
	Reasoning      *float64 `json:"output_cost_per_reasoning_token"`
	BatchInput     *float64 `json:"input_cost_per_token_batches"`
	BatchOutput    *float64 `json:"output_cost_per_token_batches"`
	BatchCacheRead *float64 `json:"cache_read_input_token_cost_batches"`
}

// scheduleStartsBy is the latest a key's first row may start: a key whose
// first row starts later would bill the undated table price until then.
var scheduleStartsBy = time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)

// priceSchedule is the embedded schedule, keyed by exact table key. It is
// package state, set once at init, so no rebuild of the model table
// (BuildModelDB, RefreshModelDB, the catalogue sync) can drop it.
var priceSchedule = mustParsePriceSchedule(priceScheduleData)

func mustParsePriceSchedule(data []byte) map[string][]scheduleRow {
	schedule, err := parsePriceSchedule(data)
	if err != nil {
		log.Fatalf("failed to parse embedded price schedule: %v", err)
	}
	return schedule
}

// parsePriceSchedule reads and checks the dated price file. Any fault is an
// error: billing the undated price quietly is what the file exists to stop.
func parsePriceSchedule(data []byte) (map[string][]scheduleRow, error) {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	var file struct {
		About  string                       `json:"_about"`
		Models map[string][]scheduleFileRow `json:"models"`
	}
	if err := dec.Decode(&file); err != nil {
		return nil, fmt.Errorf("price schedule: %w", err)
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return nil, errors.New("price schedule: data after the JSON object")
	}
	if len(file.Models) == 0 {
		return nil, errors.New("price schedule: no models")
	}
	keys := make([]string, 0, len(file.Models))
	for key := range file.Models {
		keys = append(keys, key)
	}
	sort.Strings(keys) // the same bad file always names the same fault

	out := make(map[string][]scheduleRow, len(keys))
	for _, key := range keys {
		if key == "" {
			return nil, errors.New("price schedule: an empty model key")
		}
		raw := file.Models[key]
		if len(raw) == 0 {
			return nil, fmt.Errorf("price schedule: %q has no rows", key)
		}
		rows := make([]scheduleRow, len(raw))
		for i, r := range raw {
			from, err := time.Parse(time.RFC3339, r.From)
			if err != nil {
				return nil, fmt.Errorf("price schedule: %q row %d: from %q is not an RFC 3339 instant", key, i, r.From)
			}
			from = from.UTC()
			if i == 0 && from.After(scheduleStartsBy) {
				return nil, fmt.Errorf("price schedule: %q starts at %s, after %s", key, r.From, scheduleStartsBy.Format(time.RFC3339))
			}
			if i > 0 && !from.After(rows[i-1].From) {
				return nil, fmt.Errorf("price schedule: %q row %d does not start after the row before it", key, i)
			}
			for _, f := range []struct {
				name string
				rate *float64
			}{
				{"input_cost_per_token", r.Input},
				{"output_cost_per_token", r.Output},
				{"cache_read_input_token_cost", r.CacheRead},
				{"output_cost_per_reasoning_token", r.Reasoning},
				{"input_cost_per_token_batches", r.BatchInput},
				{"output_cost_per_token_batches", r.BatchOutput},
				{"cache_read_input_token_cost_batches", r.BatchCacheRead},
			} {
				if err := checkScheduleRate(key, i, f.name, f.rate); err != nil {
					return nil, err
				}
			}
			rows[i] = scheduleRow{
				From: from, Input: *r.Input, Output: *r.Output, CacheRead: *r.CacheRead, Reasoning: *r.Reasoning,
				BatchInput: *r.BatchInput, BatchOutput: *r.BatchOutput, BatchCacheRead: *r.BatchCacheRead,
			}
		}
		out[key] = rows
	}
	return out, nil
}

// checkScheduleRate requires a present, positive, finite price.
func checkScheduleRate(key string, row int, field string, rate *float64) error {
	switch {
	case rate == nil:
		return fmt.Errorf("price schedule: %q row %d has no %s", key, row, field)
	case math.IsNaN(*rate) || math.IsInf(*rate, 0) || *rate <= 0:
		return fmt.Errorf("price schedule: %q row %d: %s %v is not a positive finite price", key, row, field, *rate)
	}
	return nil
}

// scheduleRowAt is the row of id's schedule in force at at: the last whose
// From is not after at. nil when id is not scheduled or at precedes its rows.
func scheduleRowAt(id string, at time.Time) *scheduleRow {
	var row *scheduleRow
	rows := priceSchedule[id]
	for i := range rows {
		if rows[i].From.After(at) {
			break
		}
		row = &rows[i]
	}
	return row
}

// datedPricing is m's pricing at at. For an id the schedule names, the row in
// force sets the input, output, cache-read, batch and reasoning prices, and
// the config price override is laid over it field by field: a field the
// override sets keeps the override's price, every other follows the row. An
// override of the output price also prices reasoning tokens, as it does
// without a schedule, so the row's reasoning price is not set over it.
// dated is false, and m.Pricing returned as is, when no row is in force.
func datedPricing(m *ModelInfo, at time.Time) (p PricingInfo, dated bool) {
	p = m.Pricing
	row := scheduleRowAt(m.ID, at)
	if row == nil {
		return p, false
	}
	ov := m.priceOverride
	if ov == nil {
		ov = &PricingOverride{}
	}
	// m.Pricing already carries the override's prices, so a field it sets
	// is left as it is.
	if ov.InputPerToken == nil {
		p.InputPerToken = row.Input
	}
	if ov.OutputPerToken == nil {
		p.OutputPerToken = row.Output
		p.reasoningRate = row.Reasoning
	}
	if ov.CachedInputPerToken == nil {
		p.CachedInputPerToken, p.cachedInputSet = row.CacheRead, true
	}
	if ov.BatchInputPerToken == nil {
		p.BatchInputPerToken = row.BatchInput
	}
	if ov.BatchOutputPerToken == nil {
		p.BatchOutputPerToken = row.BatchOutput
	}
	return p, true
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

// pricingOf is m's pricing at at: the stored entry's own for an unscheduled
// id, a dated copy otherwise.
func (db *ModelDB) pricingOf(m *ModelInfo, at time.Time) *PricingInfo {
	p, dated := datedPricing(m, at)
	if !dated {
		return &m.Pricing
	}
	return &p
}

// datedInfo is m as it prices at at: m itself for an unscheduled id, else a
// copy carrying the dated pricing. The stored entry is never changed.
func (db *ModelDB) datedInfo(m *ModelInfo, at time.Time) *ModelInfo {
	if m == nil {
		return nil
	}
	p, dated := datedPricing(m, at)
	if !dated {
		return m
	}
	cpy := *m
	cpy.Pricing = p
	cpy.undated = m
	if m.undated != nil {
		cpy.undated = m.undated
	}
	return &cpy
}

// ReasoningPerToken is the reasoning-token price a dated row sets, or 0 when
// none is in force (the bundled extension may still state one).
func (p PricingInfo) ReasoningPerToken() float64 { return p.reasoningRate }

// pricingClock is "now" for pricing. Nil means defaultPricingClock.
var pricingClock atomic.Pointer[func() time.Time]

// defaultPricingClock is the wall clock, unless a test build fixes it
// (clock_2027.go).
var defaultPricingClock = time.Now

// Now is the instant prices are read at when no other instant is given.
func Now() time.Time {
	if f := pricingClock.Load(); f != nil {
		return (*f)()
	}
	return defaultPricingClock()
}

// SetPricingClock makes now the pricing clock and returns a function that
// restores the previous one. For tests: the clock is process-wide, so a test
// that sets it must not run in parallel with one that reads prices.
func SetPricingClock(now func() time.Time) (restore func()) {
	prev := pricingClock.Swap(&now)
	return func() { pricingClock.Store(prev) }
}
