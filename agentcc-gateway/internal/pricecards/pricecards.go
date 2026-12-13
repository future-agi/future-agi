package pricecards

import (
	_ "embed"
	"encoding/json"
	"fmt"
	"strings"
	"time"
)

//go:embed anthropic-direct.json
var AnthropicDirectJSON []byte

const (
	StaleAfter                = 90 * 24 * time.Hour
	PreExpiryWarningLead      = 14 * 24 * time.Hour
	DefaultCIMinRemainingDays = 60
)

type PriceCertification struct {
	SourceURL  string `json:"source_url"`
	VerifiedOn string `json:"verified_on"`
	Scope      string `json:"scope,omitempty"`
}

type CardModel struct {
	ID                 string              `json:"id"`
	Canonical          string              `json:"canonical"`
	ContextLength      int                 `json:"context_length"`
	MaxOutput          int                 `json:"max_output"`
	Prices             map[string]string   `json:"prices"`
	PriceCertified     bool                `json:"price_certified"`
	PriceCertification *PriceCertification `json:"price_certification,omitempty"`
}

type PriceCard struct {
	Provider string      `json:"provider"`
	AsOf     string      `json:"as_of"`
	Currency string      `json:"currency"`
	Models   []CardModel `json:"models"`
	asOfTime time.Time
}

type ExpiryStatus struct {
	Provider       string `json:"provider"`
	AsOf           string `json:"as_of"`
	ExpiresOn      string `json:"expires_on"`
	DaysUntilStale int    `json:"days_until_stale"`
	NearStale      bool   `json:"near_stale"`
	Stale          bool   `json:"stale"`
	Warning        string `json:"warning,omitempty"`
}

func ParsePriceCard(raw []byte) (*PriceCard, error) {
	var card PriceCard
	if err := json.Unmarshal(raw, &card); err != nil {
		return nil, fmt.Errorf("parse price card: %w", err)
	}
	if card.Provider == "" {
		return nil, fmt.Errorf("price card missing provider")
	}
	t, err := time.Parse("2006-01-02", card.AsOf)
	if err != nil {
		return nil, fmt.Errorf("price card invalid as_of %q: %w", card.AsOf, err)
	}
	card.asOfTime = t.UTC()
	if len(card.Models) == 0 {
		return nil, fmt.Errorf("price card %q has no models", card.Provider)
	}
	return &card, nil
}

func LoadBundledAnthropicDirect() (*PriceCard, error) {
	return ParsePriceCard(AnthropicDirectJSON)
}

func (c *PriceCard) Stale(now time.Time) bool {
	return now.UTC().Sub(c.asOfTime) > StaleAfter
}

func (c *PriceCard) DaysUntilStale(now time.Time) int {
	rem := c.asOfTime.Add(StaleAfter).Sub(now.UTC())
	return int(rem / (24 * time.Hour))
}

func (c *PriceCard) NearStale(now time.Time, lead time.Duration) bool {
	if lead <= 0 {
		lead = PreExpiryWarningLead
	}
	return now.UTC().Sub(c.asOfTime) > StaleAfter-lead
}

func (c *PriceCard) CheckCIFreshness(now time.Time, minRemainingDays int) error {
	rem := c.DaysUntilStale(now)
	if rem < minRemainingDays {
		return fmt.Errorf(
			"price card %q (as_of=%s) has %d days until stale (< required %d days); refresh card",
			c.Provider, c.AsOf, rem, minRemainingDays,
		)
	}
	return nil
}

func (c *PriceCard) EvaluateExpiry(now time.Time) ExpiryStatus {
	rem := c.DaysUntilStale(now)
	stale := c.Stale(now)
	near := c.NearStale(now, PreExpiryWarningLead)
	status := ExpiryStatus{
		Provider:       c.Provider,
		AsOf:           c.AsOf,
		ExpiresOn:      c.asOfTime.Add(StaleAfter).Format("2006-01-02"),
		DaysUntilStale: rem,
		NearStale:      near,
		Stale:          stale,
	}
	if stale {
		status.Warning = fmt.Sprintf(
			"Direct price card for %s expired on %s; managed direct endpoints are disabled until refreshed.",
			c.Provider, status.ExpiresOn,
		)
	} else if near {
		status.Warning = fmt.Sprintf(
			"Direct price card for %s expires in %d day(s) on %s; refresh before expiry.",
			c.Provider, rem, status.ExpiresOn,
		)
	}
	return status
}

func PrometheusGaugeLine(status ExpiryStatus) string {
	provider := strings.ReplaceAll(status.Provider, `"`, `\"`)
	return fmt.Sprintf(
		"# HELP pricecard_days_until_stale Whole days remaining before bundled direct price card expires (90-day rule).\n"+
			"# TYPE pricecard_days_until_stale gauge\n"+
			"pricecard_days_until_stale{provider=\"%s\",as_of=\"%s\"} %d\n",
		provider, status.AsOf, status.DaysUntilStale,
	)
}
