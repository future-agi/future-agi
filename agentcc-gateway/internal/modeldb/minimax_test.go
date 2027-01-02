package modeldb

import (
	"math"
	"sort"
	"testing"
)

func TestMiniMaxBundledMetadata(t *testing.T) {
	db := New(BundledModels, nil)

	flash, ok := db.Get("minimax/MiniMax-M3.1-Flash")
	if !ok {
		t.Fatal("expected minimax/MiniMax-M3.1-Flash in BundledModels")
	}
	if flash.Provider != "minimax" || flash.Mode != ModeChat {
		t.Fatalf("unexpected provider/mode: %+v", flash)
	}
	if flash.MaxInputTokens != 1_000_000 || flash.MaxOutputTokens != 524_288 {
		t.Fatalf("wrong limits: %+v", flash)
	}
	if math.Abs(flash.Pricing.InputPerToken-0.15e-6) > 1e-15 ||
		math.Abs(flash.Pricing.OutputPerToken-0.60e-6) > 1e-15 ||
		math.Abs(flash.Pricing.CachedInputPerToken-0.015e-6) > 1e-15 {
		t.Fatalf("wrong prices: %+v", flash.Pricing)
	}
	if !flash.Capabilities.FunctionCalling || !flash.Capabilities.Vision ||
		!flash.Capabilities.Reasoning || !flash.Capabilities.Streaming ||
		!flash.Capabilities.PromptCaching || !flash.Capabilities.SystemMessages {
		t.Fatalf("missing capabilities: %+v", flash.Capabilities)
	}

	m3, ok := db.Get("minimax/MiniMax-M3")
	if !ok {
		t.Fatal("expected minimax/MiniMax-M3 in BundledModels")
	}
	if m3.Provider != "minimax" || m3.Mode != ModeChat || m3.MaxInputTokens != 1_000_000 {
		t.Fatalf("unexpected MiniMax-M3 metadata: %+v", m3)
	}
	if math.Abs(m3.Pricing.InputPerToken-0.3e-6) > 1e-15 ||
		math.Abs(m3.Pricing.OutputPerToken-1.2e-6) > 1e-15 ||
		math.Abs(m3.Pricing.CachedInputPerToken-0.06e-6) > 1e-15 {
		t.Fatalf("wrong MiniMax-M3 prices: %+v", m3.Pricing)
	}
	if !m3.Capabilities.Vision || !m3.Capabilities.Reasoning || !m3.Capabilities.PromptCaching {
		t.Fatalf("missing MiniMax-M3 capabilities: %+v", m3.Capabilities)
	}

	m27, ok := db.Get("minimax/MiniMax-M2.7")
	if !ok {
		t.Fatal("expected minimax/MiniMax-M2.7 in BundledModels")
	}
	if m27.Provider != "minimax" || m27.Mode != ModeChat || m27.MaxInputTokens != 204800 {
		t.Fatalf("unexpected MiniMax-M2.7 metadata: %+v", m27)
	}
	if m27.Capabilities.Vision || !m27.Capabilities.Reasoning || !m27.Capabilities.PromptCaching {
		t.Fatalf("unexpected MiniMax-M2.7 capabilities: %+v", m27.Capabilities)
	}

	// Shared catalog listing stays strictly sorted by ID with no vendor-first re-sort.
	list := db.List()
	if !sort.SliceIsSorted(list, func(i, j int) bool { return list[i].ID < list[j].ID }) {
		t.Fatal("List() from BundledModels is not sorted by ID")
	}
}
