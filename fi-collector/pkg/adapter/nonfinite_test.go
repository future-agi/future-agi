package adapter

import (
	"math"
	"strconv"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// nonFiniteTexts are strings strconv.ParseFloat accepts as NaN or ±Inf.
var nonFiniteTexts = []string{"nan", "NaN", "-inf", "Infinity", "+Inf", " -INFINITY "}

// A text cost that parses to NaN/±Inf counts as absent, like a typed
// non-finite double: the next cost key is used, or the span is unpriced.
func TestDeriveHotKeys_NonFiniteTextCostIsAbsent(t *testing.T) {
	for _, text := range nonFiniteTexts {
		t.Run(text, func(t *testing.T) {
			// The only cost key: no user cost, so token pricing applies.
			hk := DeriveHotKeys(map[string]string{"gen_ai.cost.total": text}, nil)
			if hk.CostUserSet || hk.Cost != 0 {
				t.Fatalf("non-finite total alone: %+v, want unpriced", hk)
			}

			// The next total alias is used.
			hk = DeriveHotKeys(map[string]string{"gen_ai.cost.total": text, "llm.cost.total": "0.25"}, nil)
			if !hk.CostUserSet || hk.Cost != 0.25 {
				t.Fatalf("next total alias: %+v, want 0.25", hk)
			}

			// No finite total: input + output.
			hk = DeriveHotKeys(
				map[string]string{"gen_ai.cost.total": text},
				map[string]float64{"gen_ai.cost.input": 0.01, "gen_ai.cost.output": 0.02},
			)
			if !hk.CostUserSet || math.Abs(hk.Cost-0.03) > 1e-12 {
				t.Fatalf("input+output after a non-finite total: %+v, want 0.03", hk)
			}

			// A non-finite side contributes nothing; the finite side stays.
			hk = DeriveHotKeys(map[string]string{"gen_ai.cost.input": text, "gen_ai.cost.output": "0.02"}, nil)
			if !hk.CostUserSet || hk.Cost != 0.02 {
				t.Fatalf("one non-finite side: %+v, want 0.02", hk)
			}

			// Non-finite Django keys fall through to the sender's cost.
			hk = DeriveHotKeys(
				map[string]string{"gen_ai.cost.total": text, "llm.cost.prompt": text},
				map[string]float64{"gen_ai.usage.total_cost": 0.7},
			)
			if !hk.CostUserSet || hk.Cost != 0.7 {
				t.Fatalf("sender cost after non-finite Django keys: %+v, want 0.7", hk)
			}

			// Non-finite sender cost alone: unpriced.
			hk = DeriveHotKeys(map[string]string{"gen_ai.usage.total_cost": text}, nil)
			if hk.CostUserSet || hk.Cost != 0 {
				t.Fatalf("non-finite sender total: %+v, want unpriced", hk)
			}
		})
	}
}

// Token counts read from text follow the same rule: a non-finite text count
// is absent, so the next alias is used or the count stays 0.
func TestDeriveHotKeys_NonFiniteTextTokensAreAbsent(t *testing.T) {
	for _, text := range nonFiniteTexts {
		t.Run(text, func(t *testing.T) {
			hk := DeriveHotKeys(map[string]string{
				"llm.token_count.prompt":     text,
				"gen_ai.usage.input_tokens":  "12",
				"llm.token_count.completion": text,
				"llm.token_count.total":      text,
			}, nil)
			if hk.PromptTokens != 12 || hk.CompletionTokens != 0 || hk.TotalTokens != 12 {
				t.Fatalf("tokens %+v, want prompt 12 from the next alias, completion 0, total derived 12", hk)
			}
		})
	}
}

// A typed non-finite double is unchanged: Split routes it to overflow, so the
// key is absent from attrsNumber and the next cost key wins.
func TestDeriveHotKeys_TypedNonFiniteCostUnchanged(t *testing.T) {
	for _, f := range []float64{math.NaN(), math.Inf(1), math.Inf(-1)} {
		attrs := pcommon.NewMap()
		attrs.PutDouble("gen_ai.cost.total", f)
		attrs.PutDouble("llm.cost.total", 0.5)
		str, num, boo, extra := map[string]string{}, map[string]float64{}, map[string]uint8{}, map[string]any{}
		Split(attrs, str, num, boo, extra)
		if _, ok := num["gen_ai.cost.total"]; ok {
			t.Fatalf("%v: a non-finite double must not reach attrsNumber", f)
		}
		if _, ok := extra["gen_ai.cost.total"]; !ok {
			t.Fatalf("%v: a non-finite double must go to attributes_extra", f)
		}
		if hk := DeriveHotKeys(str, num); !hk.CostUserSet || hk.Cost != 0.5 {
			t.Fatalf("%v: %+v, want the next key's 0.5", f, hk)
		}
	}
}

// Finite text values, including exponents and padding, still parse.
func TestFirstNumber_FiniteTextStillParses(t *testing.T) {
	for text, want := range map[string]float64{"0.5": 0.5, " 1e-3 ": 0.001, "-2": -2, "42": 42} {
		if v, ok := firstNumber(map[string]string{"k": text}, nil, []string{"k"}); !ok || v != want {
			t.Errorf("%q: got %v %v, want %v", text, v, ok, want)
		}
	}
	// Out of range parses to ±Inf with an error: absent as before.
	if _, ok := firstNumber(map[string]string{"k": "1e400"}, nil, []string{"k"}); ok {
		t.Error("1e400 must be absent")
	}
}

// Two finite sides whose sum overflows to ±Inf (1e308 + 1e308) count as
// absent too, in the same fallback order: the sender's cost, else unpriced.
// Text and typed values alike.
func TestDeriveHotKeys_OverflowingCostSumIsAbsent(t *testing.T) {
	for _, sign := range []string{"", "-"} {
		big := sign + "1e308"
		bigNum, _ := strconv.ParseFloat(big, 64)
		t.Run("text"+sign, func(t *testing.T) {
			// Django keys only: unpriced.
			hk := DeriveHotKeys(map[string]string{"gen_ai.cost.input": big, "gen_ai.cost.output": big}, nil)
			if hk.CostUserSet || hk.Cost != 0 {
				t.Fatalf("overflowing sum alone: %+v, want unpriced", hk)
			}
			// Then the sender's total.
			hk = DeriveHotKeys(map[string]string{"gen_ai.cost.input": big, "llm.cost.completion": big, "gen_ai.usage.total_cost": "0.7"}, nil)
			if !hk.CostUserSet || hk.Cost != 0.7 {
				t.Fatalf("sender cost after an overflowing sum: %+v, want 0.7", hk)
			}
			// The sender's own input + output overflowing: unpriced.
			hk = DeriveHotKeys(map[string]string{"gen_ai.usage.input_cost": big, "gen_ai.usage.output_cost": big}, nil)
			if hk.CostUserSet || hk.Cost != 0 {
				t.Fatalf("overflowing sender sum: %+v, want unpriced", hk)
			}
		})
		t.Run("typed"+sign, func(t *testing.T) {
			hk := DeriveHotKeys(nil, map[string]float64{"gen_ai.cost.input": bigNum, "gen_ai.cost.output": bigNum})
			if hk.CostUserSet || hk.Cost != 0 {
				t.Fatalf("overflowing typed sum: %+v, want unpriced", hk)
			}
			hk = DeriveHotKeys(nil, map[string]float64{"gen_ai.cost.input": bigNum, "gen_ai.cost.output": bigNum, "gen_ai.usage.input_cost": 0.25})
			if !hk.CostUserSet || hk.Cost != 0.25 {
				t.Fatalf("sender input after an overflowing typed sum: %+v, want 0.25", hk)
			}
		})
	}
	// A large sum that stays finite is kept; a negative side is absent, not
	// subtracted.
	hk := DeriveHotKeys(map[string]string{"gen_ai.cost.input": "1e308", "gen_ai.cost.output": "-1e308"}, nil)
	if !hk.CostUserSet || hk.Cost != 1e308 {
		t.Fatalf("finite large side with a negative side: %+v, want user-set 1e308", hk)
	}
	hk = DeriveHotKeys(map[string]string{"gen_ai.cost.input": "1e308", "gen_ai.cost.output": "1"}, nil)
	if !hk.CostUserSet || hk.Cost != 1e308 {
		t.Fatalf("finite large sum: %+v, want 1e308", hk)
	}
}
