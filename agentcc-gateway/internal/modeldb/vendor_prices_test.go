package modeldb

import "testing"

func priced(in, out float64) *PricingOverride {
	return &PricingOverride{InputPerToken: &in, OutputPerToken: &out}
}

func listed(provider string, in float64) *ModelInfo {
	return &ModelInfo{Provider: provider, Mode: ModeChat, Pricing: PricingInfo{InputPerToken: in, OutputPerToken: in}}
}

// A price in the config that names a vendor counts at that vendor, whatever name
// its connection has, and not at another one.
func TestAPriceForOneVendorCountsAtThatVendorOnly(t *testing.T) {
	t.Parallel()
	overrides := map[string]ModelOverride{
		"deepseek/flash": {Provider: "openrouter", Pricing: priced(1, 1)},
		"plain":          {Provider: "azure", Pricing: priced(1, 1)},
		"any":            {Pricing: priced(1, 1)},
		"caps":           {Provider: "openrouter", MaxInputTokens: new(int)},
		"maker/own":      {Provider: "openrouter", Pricing: priced(1, 1)},
		"in-house":       {Provider: "acme", Pricing: priced(1, 1)},
		"gemini/carbon":  {Provider: "google", Pricing: priced(1, 1)},
	}
	list := map[string]*ModelInfo{
		"flash": listed("deepseek", 3), "deepseek/flash": listed("deepseek", 3), "plain": listed("openai", 3), "any": listed("openai", 3),
		"caps": listed("openai", 3), "in-house": listed("openai", 3), "gemini/carbon": listed("gemini", 3),
	}
	managed := map[string]*ModelInfo{"openrouter/deepseek/other": listed("openrouter", 9)}
	for _, tc := range []struct {
		name, model string
		served      []string
		want        float64
	}{
		{"the model's own vendor", "flash", []string{"deepseek"}, 3},
		{"the model's own vendor, with its prefix", "deepseek/flash", []string{"deepseek"}, 3},
		{"the vendor it names", "deepseek/flash", []string{"openrouter"}, 1},
		{"the vendor it names, by the address", "deepseek/flash", []string{"team-router", "", "openrouter"}, 1},
		{"the vendor it names, under a longer name", "deepseek/flash", []string{"openrouter-eu"}, 1},
		{"a connection that nothing is known of", "deepseek/flash", []string{"team-router", "", ""}, 1},
		{"no connection", "deepseek/flash", nil, 1},
		{"a plain name at the vendor it names", "plain", []string{"azure"}, 1},
		{"a plain name at another", "plain", []string{"openai"}, 3},
		{"a price for no vendor", "any", []string{"openai"}, 1},
		{"a price for a vendor nobody knows", "in-house", []string{"openai"}, 1},
		{"the only price of a model", "maker/own", []string{"openai"}, 1},
		{"another name of the vendor", "gemini/carbon", []string{"my-google", "gemini"}, 1},
		{"an override without a price", "caps", []string{"openai"}, 3},
	} {
		for name, db := range map[string]*ModelDB{"own": New(list, overrides), "with managed": NewWithExtra(list, managed, overrides)} {
			served := db.ServedBy(tc.served...)
			for which, view := range map[string]*ModelDB{"": served, " without managed": served.WithoutManaged(), " with list prices": served.WithListPrices()} {
				got, ok := view.GetPricing(tc.model)
				if !ok || got.InputPerToken != tc.want {
					t.Errorf("%s, %s%s: price %+v, want %v", tc.name, name, which, got, tc.want)
				}
			}
			if lent := db.WithListPrices().ServedBy(tc.served...); !lent.listPrices {
				t.Errorf("%s: the list prices of other vendors are lost", tc.name)
			}
			if prepaid := db.ForPrepaidKeys().ServedBy(tc.served...); !prepaid.prepaid || (prepaid.own != nil && !prepaid.own.prepaid) {
				t.Errorf("%s, %s: prepaid flag is lost across ServedBy", tc.name, name)
			}
			for order, both := range map[string]*ModelDB{
				"prepaid then list": db.ForPrepaidKeys().WithListPrices().ServedBy(tc.served...),
				"list then prepaid": db.WithListPrices().ForPrepaidKeys().ServedBy(tc.served...),
			} {
				if !both.prepaid || !both.listPrices || (both.own != nil && !both.own.prepaid) {
					t.Errorf("%s, %s (%s): flags lost across ServedBy (prepaid=%v listPrices=%v)", tc.name, name, order, both.prepaid, both.listPrices)
				}
			}
		}
	}
	if db := New(list, map[string]ModelOverride{"any": overrides["any"], "maker/own": overrides["maker/own"]}); db.NamesVendors() {
		t.Error("a database with nothing to leave out keeps views")
	}
	var none *ModelDB
	if none.ServedBy("openai") != nil || none.NamesVendors() {
		t.Error("a missing database is not answered as one")
	}
}
