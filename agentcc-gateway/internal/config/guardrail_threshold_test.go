package config

import (
	"math"
	"strings"
	"testing"
)

func TestValidate_GuardrailThresholds(t *testing.T) {
	badValues := []struct {
		name string
		val  float64
	}{
		{"negative", -0.1},
		{"above_one", 1.1},
		{"nan", math.NaN()},
		{"pos_inf", math.Inf(1)},
		{"neg_inf", math.Inf(-1)},
	}

	for _, tc := range badValues {
		t.Run("rule/"+tc.name, func(t *testing.T) {
			c := DefaultConfig()
			c.Guardrails.Rules = []GuardrailRuleConfig{
				{Name: "pii-detection", Stage: "pre", Action: "block", Threshold: tc.val},
			}
			err := c.Validate()
			if err == nil || !strings.Contains(err.Error(), "threshold") {
				t.Fatalf("Validate() = %v, want threshold range error", err)
			}
		})

		t.Run("key_override/"+tc.name, func(t *testing.T) {
			c := DefaultConfig()
			v := tc.val
			c.Auth.Keys = []AuthKeyConfig{
				{
					Name: "k1",
					Key:  "test-key-value",
					Guardrails: &KeyGuardrailPolicyConfig{
						Overrides: []KeyGuardrailOverride{
							{Name: "pii-detection", Threshold: &v},
						},
					},
				},
			}
			err := c.Validate()
			if err == nil || !strings.Contains(err.Error(), "threshold") {
				t.Fatalf("Validate() = %v, want threshold range error", err)
			}
		})
	}

	for _, good := range []float64{0, 0.5, 1.0} {
		c := DefaultConfig()
		v := good
		c.Guardrails.Rules = []GuardrailRuleConfig{
			{Name: "pii-detection", Stage: "pre", Action: "block", Threshold: good},
		}
		c.Auth.Keys = []AuthKeyConfig{
			{
				Name: "k1",
				Key:  "test-key-value",
				Guardrails: &KeyGuardrailPolicyConfig{
					Overrides: []KeyGuardrailOverride{
						{Name: "pii-detection", Threshold: &v},
					},
				},
			},
		}
		if err := c.Validate(); err != nil {
			t.Fatalf("Validate() rejected valid threshold %v: %v", good, err)
		}
	}
}
