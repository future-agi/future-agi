package pricing

import (
	"bytes"
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/pricingname"
)

// price_schedule.json is a byte copy of the gateway's
// agentcc-gateway/internal/modeldb/price_schedule.json; a test checks it. It
// dates the per-token prices of the models whose rate changes at a known
// instant: the row in force at a span's start time prices the span, whatever
// the price table says.
//
//go:embed price_schedule.json
var embeddedSchedule []byte

// embeddedSched is the parsed schedule. A bad file fails at start-up.
var embeddedSched = mustParseSchedule(embeddedSchedule)

// firstRowLatest is the latest instant a key's first row may begin at, so
// that no span is older than the schedule.
var firstRowLatest = time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)

// scheduleRow holds the rates the collector bills: input and output. The
// file's other fields are decoded and checked but not billed here.
type scheduleRow struct {
	from   time.Time
	input  float64
	output float64
}

// schedule maps a price-table key to its rows, oldest first.
type schedule map[string][]scheduleRow

// fileRow declares every field of a row. Unknown fields are refused.
type fileRow struct {
	From                           string  `json:"from"`
	InputCostPerToken              float64 `json:"input_cost_per_token"`
	OutputCostPerToken             float64 `json:"output_cost_per_token"`
	CacheReadInputTokenCost        float64 `json:"cache_read_input_token_cost"`
	OutputCostPerReasoningToken    float64 `json:"output_cost_per_reasoning_token"`
	InputCostPerTokenBatches       float64 `json:"input_cost_per_token_batches"`
	OutputCostPerTokenBatches      float64 `json:"output_cost_per_token_batches"`
	CacheReadInputTokenCostBatches float64 `json:"cache_read_input_token_cost_batches"`
}

type scheduleFile struct {
	About  string               `json:"_about"`
	Models map[string][]fileRow `json:"models"`
}

func mustParseSchedule(raw []byte) schedule {
	s, err := parseSchedule(raw)
	if err != nil {
		panic("pricing: price_schedule.json: " + err.Error())
	}
	return s
}

// parseSchedule decodes and checks a schedule file: every field of a row is
// declared and none is unknown, every rate is positive and finite, a key's
// rows are in ascending date order, and its first row is no later than
// 2026-01-01.
func parseSchedule(raw []byte) (schedule, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	var f scheduleFile
	if err := dec.Decode(&f); err != nil {
		return nil, fmt.Errorf("decode: %w", err)
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return nil, errors.New("decode: data after the object")
	}
	if len(f.Models) == 0 {
		return nil, errors.New("no models")
	}
	out := make(schedule, len(f.Models))
	for key, rows := range f.Models {
		if len(rows) == 0 {
			return nil, fmt.Errorf("%s: no rows", key)
		}
		for i, r := range rows {
			from, err := time.Parse(time.RFC3339, r.From)
			if err != nil {
				return nil, fmt.Errorf("%s row %d: from: %w", key, i, err)
			}
			from = from.UTC()
			if i == 0 && from.After(firstRowLatest) {
				return nil, fmt.Errorf("%s: the first row begins %s, after 2026-01-01T00:00:00Z", key, r.From)
			}
			if i > 0 && !from.After(out[key][i-1].from) {
				return nil, fmt.Errorf("%s row %d: rows must be in ascending date order", key, i)
			}
			for name, v := range map[string]float64{
				"input_cost_per_token":                r.InputCostPerToken,
				"output_cost_per_token":               r.OutputCostPerToken,
				"cache_read_input_token_cost":         r.CacheReadInputTokenCost,
				"output_cost_per_reasoning_token":     r.OutputCostPerReasoningToken,
				"input_cost_per_token_batches":        r.InputCostPerTokenBatches,
				"output_cost_per_token_batches":       r.OutputCostPerTokenBatches,
				"cache_read_input_token_cost_batches": r.CacheReadInputTokenCostBatches,
			} {
				if !(v > 0) || math.IsInf(v, 0) {
					return nil, fmt.Errorf("%s row %d: %s must be positive and finite, got %v", key, i, name, v)
				}
			}
			out[key] = append(out[key], scheduleRow{from: from, input: r.InputCostPerToken, output: r.OutputCostPerToken})
		}
	}
	return out, nil
}

// rowAt is the row in force for key at an instant: the last whose date is not
// after it. ok=false when the key is unscheduled or the instant precedes its
// first row.
func (s schedule) rowAt(key string, at time.Time) (scheduleRow, bool) {
	rows := s[key]
	for i := len(rows) - 1; i >= 0; i-- {
		if !at.Before(rows[i].from) {
			return rows[i], true
		}
	}
	return scheduleRow{}, false
}

// clock is the pricing clock, read for a span that carries no time.
var clock = time.Now

// WithPricedAt returns ctx carrying the instant a span is priced at: its
// start time. Without one, prices are read at the clock.
func WithPricedAt(ctx context.Context, at time.Time) context.Context {
	return pricingname.WithPricedAt(ctx, at)
}

// PricedAtFrom returns the instant WithPricedAt stored.
func PricedAtFrom(ctx context.Context) (time.Time, bool) {
	return pricingname.PricedAtFrom(ctx)
}

// pricedAt is the instant a call is priced at: the context's time, else the
// clock. A zero time is absent, never year 1.
func pricedAt(ctx context.Context) time.Time {
	if at, ok := PricedAtFrom(ctx); ok && !at.IsZero() {
		return at
	}
	return clock()
}
