package adapter

import (
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// A PricingName read from a span's attributes gives the model and provider
// answers DeriveHotKeys and ProviderIs give for the attributes Split stores.
func TestReadPricingNameMatchesSplit(t *testing.T) {
	cases := []struct {
		name  string
		build func(m pcommon.Map)
	}{
		{"first model alias wins", func(m pcommon.Map) {
			m.PutStr("gen_ai.response.model", "gpt-4o-2024-08-06")
			m.PutStr("llm.model_name", "gpt-4o")
		}},
		{"empty alias is skipped", func(m pcommon.Map) {
			m.PutStr("llm.model_name", "")
			m.PutStr("llm.request.model", "claude-3-5-sonnet-20241022")
		}},
		{"non-string model is not a name", func(m pcommon.Map) {
			m.PutInt("llm.model_name", 4111111111111111)
			m.PutEmptyBytes("gen_ai.request.model").FromRaw([]byte("gpt-4o"))
		}},
		{"no aliases", func(m pcommon.Map) {
			m.PutStr("llm.prompt.model", "gpt-4o")
			m.PutStr("LLM.MODEL_NAME", "gpt-4o")
		}},
		{"provider past the first alias", func(m pcommon.Map) {
			m.PutStr("gen_ai.provider.name", "openai")
			m.PutStr("llm.provider", "OpenRouter")
			m.PutStr("gen_ai.request.model", "openai/gpt-4o")
		}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			m := pcommon.NewMap()
			tc.build(m)
			str := map[string]string{}
			Split(m, str, map[string]float64{}, map[string]uint8{}, map[string]any{})
			hot := DeriveHotKeys(str, map[string]float64{})
			p := ReadPricingName(m)
			if p.Model() != hot.Model {
				t.Fatalf("model = %q, want %q", p.Model(), hot.Model)
			}
			if p.ProviderIs("openrouter") != ProviderIs(str, "openrouter") {
				t.Fatal("provider check differs from the stored attributes")
			}
		})
	}
}

func TestReadPricingNameKeepsOnlyPricingKeys(t *testing.T) {
	m := pcommon.NewMap()
	m.PutStr("input.value", "jane.doe@example.com")
	m.PutStr("llm.model_name", "gpt-4o")
	m.PutStr("llm.system", "openai")
	p := ReadPricingName(m)
	if len(p.attrs) != 2 || p.attrs["llm.model_name"] != "gpt-4o" || p.attrs["llm.system"] != "openai" {
		t.Fatalf("pricing attributes = %v", p.attrs)
	}
	if ReadPricingName(pcommon.NewMap()).attrs != nil {
		t.Fatal("a span without pricing attributes allocated a map")
	}
}

func TestPricingNameEqual(t *testing.T) {
	a := pcommon.NewMap()
	a.PutStr("llm.model_name", "gpt-4o")
	b := pcommon.NewMap()
	b.PutStr("llm.model_name", "<EMAIL_ADDRESS>")
	if !ReadPricingName(a).Equal(ReadPricingName(a)) {
		t.Fatal("equal readings compared unequal")
	}
	if ReadPricingName(a).Equal(ReadPricingName(b)) {
		t.Fatal("different readings compared equal")
	}
	if !(PricingName{}).Equal(ReadPricingName(pcommon.NewMap())) {
		t.Fatal("empty readings compared unequal")
	}
}
