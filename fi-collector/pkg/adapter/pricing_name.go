package adapter

import (
	"maps"
	"slices"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// PricingName holds the attributes token pricing reads from one span: the
// model name aliases (modelNameKeys) and the provider aliases (providerKeys),
// as Split stores them in attrs_string. Model and ProviderIs read it as
// DeriveHotKeys and the package ProviderIs read attrs_string, so a span
// priced from a PricingName read before its attributes changed is priced as
// it would have been then.
type PricingName struct {
	attrs map[string]string // nil when the span has none of the aliases
}

// ReadPricingName reads the model and provider aliases of attrs as Split
// does: string values only, matched by the exact key, and the last of
// repeated keys wins.
func ReadPricingName(attrs pcommon.Map) PricingName {
	var p PricingName
	attrs.Range(func(k string, v pcommon.Value) bool {
		if v.Type() != pcommon.ValueTypeStr || !isPricingKey(k) {
			return true
		}
		if p.attrs == nil {
			p.attrs = make(map[string]string, 2)
		}
		p.attrs[k] = v.Str()
		return true
	})
	return p
}

func isPricingKey(k string) bool {
	return slices.Contains(modelNameKeys, k) || slices.Contains(providerKeys, k)
}

// Model is the model name DeriveHotKeys would read (HotKeys.Model).
func (p PricingName) Model() string {
	return firstString(p.attrs, modelNameKeys)
}

// ProviderIs is ProviderIs over these attributes.
func (p PricingName) ProviderIs(provider string) bool {
	return ProviderIs(p.attrs, provider)
}

// Equal reports whether p and o hold the same attributes.
func (p PricingName) Equal(o PricingName) bool {
	return maps.Equal(p.attrs, o.attrs)
}
