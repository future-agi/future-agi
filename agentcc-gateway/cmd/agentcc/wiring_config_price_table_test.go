package main

import (
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/server"
)

// The injected price lookup is given a provider's id, so for one in the
// gateway's config it reads the price table that the provider states.
func TestInjectedPricesKnowAConfigProvidersPriceTable(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	var ptr atomic.Pointer[modeldb.ModelDB]
	ptr.Store(db)
	registry, err := providers.NewRegistry(&config.Config{})
	if err != nil {
		t.Fatal(err)
	}
	p, err := gemini.New("my-gemini", config.ProviderConfig{APIKey: "k", BaseURL: "https://generativelanguage.googleapis.com", APIFormat: "gemini"})
	if err != nil {
		t.Fatal(err)
	}
	registry.RegisterProvider("my-gemini", p, nil)

	d := &wiringDeps{}
	d.seedInjected(func() *modeldb.ModelDB { return db })
	d.handlers = server.NewHandlers(registry, nil, 0, time.Second, time.Second, nil, nil, nil, nil, nil, nil, nil, nil, config.StreamingGuardrailConfig{}, &ptr, nil, nil, nil)

	card, ok := d.prices("my-gemini", "gemini-2.5-pro", "")
	if !ok || card.Prompt != 1.5e-6 || card.Completion != 7.5e-6 {
		t.Errorf("card %v/%v (%v), want the Gemini API's", card.Prompt, card.Completion, ok)
	}
}
