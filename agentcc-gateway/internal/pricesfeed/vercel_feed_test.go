package pricesfeed

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestPriceFeedListsVercelAtProviderRate(t *testing.T) {
	in := []Input{{
		ProviderID:       "vercel",
		CatalogSource:    "vercel",
		ModelID:          "openai/gpt-4o",
		EndpointID:       "vercel:vercel:openai/gpt-4o",
		UpstreamProvider: "vercel",
		Card: models.PriceCard{
			Prompt:     2.5e-6,
			Completion: 10e-6,
			CacheRead:  1.25e-6,
		},
	}}

	feed, err := Build(in, 0, SchemaVersion)
	if err != nil {
		t.Fatalf("Build with vercel source: %v", err)
	}

	var doc Document
	if err := json.Unmarshal(feed.Body, &doc); err != nil {
		t.Fatalf("unmarshal feed: %v", err)
	}
	if doc.SchemaVersion != SchemaVersion {
		t.Errorf("schema_version = %q, want %q", doc.SchemaVersion, SchemaVersion)
	}
	if doc.OneKeyMarkupBps != 0 {
		t.Errorf("one_key_markup_bps = %d, want 0", doc.OneKeyMarkupBps)
	}
	if len(doc.Sources) != 1 || doc.Sources[0].ProviderID != "vercel" || doc.Sources[0].CatalogSource != "vercel" {
		t.Fatalf("sources = %+v, want single vercel source", doc.Sources)
	}
	if len(doc.Offers) != 1 {
		t.Fatalf("offers = %d, want 1", len(doc.Offers))
	}
	o := doc.Offers[0]
	if o.CatalogSource != "vercel" || o.ModelID != "openai/gpt-4o" {
		t.Fatalf("offer = %+v", o)
	}
	for _, dim := range o.Dimensions {
		if dim.ProviderRateUSD == nil && dim.NominalOneKeyRateUSD == nil {
			continue
		}
		if dim.ProviderRateUSD == nil || dim.NominalOneKeyRateUSD == nil || *dim.NominalOneKeyRateUSD != *dim.ProviderRateUSD {
			t.Errorf("dimension %s: nominal_one_key_rate_usd=%v != provider_rate_usd=%v (must pass through unchanged at 0 markup)",
				dim.Name, dim.NominalOneKeyRateUSD, dim.ProviderRateUSD)
		}
	}
	if d := dimension(t, o, "uncached_input"); *d.ProviderRateUSD != "0.0000025" || *d.NominalOneKeyRateUSD != "0.0000025" {
		t.Errorf("uncached_input = %+v", d)
	}
	if d := dimension(t, o, "output"); *d.ProviderRateUSD != "0.00001" || *d.NominalOneKeyRateUSD != "0.00001" {
		t.Errorf("output = %+v", d)
	}
	if d := dimension(t, o, "cache_read"); *d.ProviderRateUSD != "0.00000125" || *d.NominalOneKeyRateUSD != "0.00000125" {
		t.Errorf("cache_read = %+v", d)
	}
}
