package config

import (
	"math"
	"strings"
	"testing"
)

// thresholdConfig sets threshold on a rule, or on a key's override of it.
func thresholdConfig(threshold float64, override bool) *Config {
	c := DefaultConfig()
	if !override {
		c.Guardrails.Rules = []GuardrailRuleConfig{
			{Name: "pii-detection", Stage: "pre", Action: "block", Threshold: threshold},
		}
		return c
	}
	c.Auth.Keys = []AuthKeyConfig{{
		Name: "k1",
		Key:  "test-key-value",
		Guardrails: &KeyGuardrailPolicyConfig{
			Overrides: []KeyGuardrailOverride{{Name: "pii-detection", Threshold: &threshold}},
		},
	}}
	return c
}

func TestValidate_GuardrailThresholds(t *testing.T) {
	for _, override := range []bool{false, true} {
		for _, bad := range []float64{math.NaN(), math.Inf(1), math.Inf(-1)} {
			if err := thresholdConfig(bad, override).Validate(); err == nil || !strings.Contains(err.Error(), "threshold") {
				t.Errorf("threshold %v, override %v: Validate() = %v, want threshold error", bad, override, err)
			}
		}

		// A finite one starts the gateway, as in v1.68. The log names it when
		// it is outside 0 to 1.
		for threshold, warned := range map[float64]bool{0: false, 0.5: false, 1: false, 1.5: true, 80: true, -1: true} {
			buf := captureDefaultSlog(t)
			c := thresholdConfig(threshold, override)
			if err := c.Validate(); err != nil {
				t.Errorf("threshold %v, override %v: Validate() = %v, want nil", threshold, override, err)
			}
			if got := strings.Contains(buf.String(), "guardrail threshold is outside 0 to 1"); got != warned {
				t.Errorf("threshold %v, override %v: warned %v, want %v: %s", threshold, override, got, warned, buf)
			}
			kept := 0.0
			if override {
				kept = *c.Auth.Keys[0].Guardrails.Overrides[0].Threshold
			} else {
				kept = c.Guardrails.Rules[0].Threshold
			}
			if kept != threshold {
				t.Errorf("threshold %v became %v", threshold, kept)
			}
		}
	}
}
