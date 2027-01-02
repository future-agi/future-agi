package sources

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"math"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/catalog/pricecards"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
)

const (
	// StaleAfter is how old a price card may be (from its as_of date) before its
	// models are marked stale_price and drop out of managed eligibility.
	StaleAfter = 90 * 24 * time.Hour
	// CIFreshnessMinRemainingDays is the minimum rolling days remaining required
	// by CI before a bundled price card must be re-verified (OME-1518).
	CIFreshnessMinRemainingDays = 60
	// PreExpiryWarningLead is the lead window before StaleAfter during which
	// ExpiryStatus emits a near-expiry warning metric/banner (OME-1518).
	PreExpiryWarningLead = 14 * 24 * time.Hour
)

// PriceCard is a direct provider's list prices: the catalog of a managed
// provider whose catalog_source is price_card (catalog/pricecards/
// <provider_id>.json, or the provider's price_card_file).
type PriceCard struct {
	// Provider is the gateway provider id the card prices.
	Provider string `json:"provider"`
	// UpstreamSlug names the upstream, its endpoints' upstream_provider.
	UpstreamSlug string `json:"upstream_slug"`
	// UpstreamFeeBps is what the upstream adds on top of these prices; it
	// must equal the provider's effective upstream_fee_bps (Resolve).
	UpstreamFeeBps int `json:"upstream_fee_bps"`
	// AsOf is the day ("2026-10-01") the prices were read from SourceURL.
	AsOf      string `json:"as_of"`
	SourceURL string `json:"source_url"`
	// Notes say where the prices came from and what is left to confirm.
	Notes string `json:"notes,omitempty"`
	// DataCollection (allow, deny or unknown, the default), ZDR and Regions
	// are the account's data terms, on every endpoint of the card.
	DataCollection string          `json:"data_collection,omitempty"`
	ZDR            *bool           `json:"zdr,omitempty"`
	Regions        []string        `json:"regions,omitempty"`
	Models         []PriceCardItem `json:"models"`

	asOf time.Time
}

// PriceCardItem is one model of a price card.
type PriceCardItem struct {
	// ID is the provider's own model id, the one sent upstream.
	ID string `json:"id"`
	// Canonical is the model's canonical id; empty is derived
	// (catalog.Canonical).
	Canonical           string            `json:"canonical,omitempty"`
	Name                string            `json:"name,omitempty"`
	Mode                modeldb.ModelMode `json:"mode,omitempty"`
	ContextLength       int               `json:"context_length,omitempty"`
	MaxOutput           int               `json:"max_output,omitempty"`
	Prices              *CardPrices       `json:"prices,omitempty"`
	SupportedParameters []string          `json:"supported_parameters,omitempty"`
	Modalities          *Modalities       `json:"modalities,omitempty"`
	// PriceCertified, when explicitly false, marks a row whose native ID or
	// rates have not been certified yet so it stays excluded from managed
	// endpoints even when the card itself is fresh.
	PriceCertified *bool `json:"price_certified,omitempty"`
}

// CardPrices are a card model's prices in USD per token (prompt, completion,
// cache_read, cache_write) or per unit (request, image), as decimal strings
// or numbers. A model with no prices object, or with prices that cannot bill
// a call by themselves (no prompt, completion or request price above zero),
// is listed unpriced: a direct upstream reports no cost to bill it by.
type CardPrices struct {
	hasPrompt     bool  // prompt key present in JSON
	hasCompletion bool  // completion key present in JSON
	Prompt        price `json:"prompt"`
	Completion    price `json:"completion"`
	CacheRead     price `json:"cache_read"`
	CacheWrite    price `json:"cache_write"`
	Request       price `json:"request"`
	Image         price `json:"image"`
	Audio         price `json:"audio"`
}

// UnmarshalJSON refuses charging dimensions this price representation cannot
// carry. Silently dropping a price line would understate a managed charge.
func (p *CardPrices) UnmarshalJSON(b []byte) error {
	type plain CardPrices
	var value plain
	decoder := json.NewDecoder(bytes.NewReader(b))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&value); err != nil {
		return err
	}
	*p = CardPrices(value)
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(b, &fields); err != nil {
		return err
	}
	_, p.hasPrompt = fields["prompt"]
	_, p.hasCompletion = fields["completion"]
	return nil
}

func (p *CardPrices) completeForMode(mode modeldb.ModelMode) bool {
	if p == nil {
		return false
	}
	if p.hasPrompt == p.hasCompletion {
		return true
	}
	switch mode {
	case modeldb.ModeEmbedding, modeldb.ModeAudioSpeech, modeldb.ModeRerank:
		return p.hasPrompt && !p.hasCompletion && p.Prompt > 0
	}
	return false
}

// Modalities are what a card model takes in and puts out.
type Modalities struct {
	Input  []string `json:"input"`
	Output []string `json:"output"`
}

// price is a non-negative price read from a decimal string or a number.
type price float64

func (p *price) UnmarshalJSON(b []byte) error {
	s := strings.Trim(string(b), `"`)
	v, err := strconv.ParseFloat(s, 64)
	if err != nil {
		return fmt.Errorf("price %s is not a number", b)
	}
	if v < 0 || math.IsNaN(v) || math.IsInf(v, 0) {
		return errors.New("price must be finite and non-negative")
	}
	*p = price(v)
	return nil
}

// ParsePriceCard reads and checks a price card.
func ParsePriceCard(body []byte) (*PriceCard, error) {
	var c PriceCard
	if err := json.Unmarshal(body, &c); err != nil {
		return nil, fmt.Errorf("parsing price card: %w", err)
	}
	if err := c.validate(); err != nil {
		return nil, fmt.Errorf("price card %q: %w", c.Provider, err)
	}
	return &c, nil
}

func (c *PriceCard) validate() error {
	var err error
	switch {
	case c.UpstreamSlug == "":
		return errors.New("upstream_slug is required")
	case c.UpstreamFeeBps < 0:
		return errors.New("upstream_fee_bps must not be negative")
	case len(c.Models) == 0:
		return errors.New("lists no models")
	}
	if c.asOf, err = time.Parse(time.DateOnly, c.AsOf); err != nil {
		return fmt.Errorf("as_of must be a date (2026-10-01); got %q", c.AsOf)
	}
	switch c.DataCollection {
	case "", catalog.DataCollectionAllow, catalog.DataCollectionDeny, catalog.DataCollectionUnknown:
	default:
		return fmt.Errorf("data_collection must be allow, deny or unknown; got %q", c.DataCollection)
	}
	seen := make(map[string]bool, len(c.Models))
	for i, m := range c.Models {
		switch {
		case m.ID == "":
			return fmt.Errorf("models[%d] has no id", i)
		case seen[m.ID]:
			return fmt.Errorf("model %q is listed twice", m.ID)
		case m.Canonical != "" && strings.Count(m.Canonical, "/") != 1:
			return fmt.Errorf("model %q: canonical %q is not vendor/model", m.ID, m.Canonical)
		}
		seen[m.ID] = true
	}
	return nil
}

// LoadPriceCard reads providerID's card from path, or, when path is empty,
// the card bundled for providerID. The card must name providerID.
func LoadPriceCard(path, providerID string) (*PriceCard, error) {
	var body []byte
	var err error
	if path == "" {
		body, err = fs.ReadFile(pricecards.FS, providerID+".json")
		if errors.Is(err, fs.ErrNotExist) {
			return nil, fmt.Errorf("provider %q: no price_card_file and no bundled card %s.json", providerID, providerID)
		}
	} else {
		body, err = os.ReadFile(path)
	}
	if err != nil {
		return nil, fmt.Errorf("provider %q: reading its price card: %w", providerID, err)
	}
	card, err := ParsePriceCard(body)
	if err != nil {
		return nil, err
	}
	if card.Provider != providerID {
		return nil, fmt.Errorf("provider %q: its price card is for provider %q", providerID, card.Provider)
	}
	return card, nil
}

// Stale reports whether the card is too old to bill by at now.
func (c *PriceCard) Stale(now time.Time) bool { return now.Sub(c.asOf) > StaleAfter }

// DaysUntilStale returns whole days remaining until the card becomes stale at
// now (negative when already stale).
func (c *PriceCard) DaysUntilStale(now time.Time) int {
	rem := c.asOf.Add(StaleAfter).Sub(now)
	if rem < 0 {
		return int(rem/(24*time.Hour)) - 1
	}
	return int(rem / (24 * time.Hour))
}

// NearStale reports whether the card is within lead of becoming stale (or
// already stale) at now, supporting pre-expiry monitoring alerts.
func (c *PriceCard) NearStale(now time.Time, lead time.Duration) bool {
	if lead < 0 {
		lead = 0
	}
	return now.Sub(c.asOf) > StaleAfter-lead
}

// CheckCIFreshness enforces the rolling remaining-freshness CI gate (e.g., 60
// days remaining before the 90-day stale cutoff) so CI fails proactively as a
// bundled price card ages (OME-1518).
func (c *PriceCard) CheckCIFreshness(now time.Time, minRemainingDays int) error {
	rem := c.DaysUntilStale(now)
	if rem < minRemainingDays {
		return fmt.Errorf("price card %q (as_of %s) has only %d days remaining before 90-day expiry (minimum required: %d days)",
			c.Provider, c.AsOf, rem, minRemainingDays)
	}
	return nil
}

// PriceCardExpiryStatus summarizes a price card's freshness and pre-expiry
// warning banner/metric state for monitoring and admin inspection.
type PriceCardExpiryStatus struct {
	Provider       string `json:"provider"`
	AsOf           string `json:"as_of"`
	DaysUntilStale int    `json:"days_until_stale"`
	// NearStale is true within PreExpiryWarningLead of the stale cutoff and
	// stays true once the card is stale.
	NearStale     bool   `json:"near_stale"`
	Stale         bool   `json:"stale"`
	WarningBanner string `json:"warning_banner,omitempty"`
}

// ExpiryStatus evaluates the card at now using PreExpiryWarningLead (14 days)
// and emits an actionable warning banner when expiring soon or already stale.
func (c *PriceCard) ExpiryStatus(now time.Time) PriceCardExpiryStatus {
	rem := c.DaysUntilStale(now)
	stale := c.Stale(now)
	near := c.NearStale(now, PreExpiryWarningLead)
	status := PriceCardExpiryStatus{
		Provider:       c.Provider,
		AsOf:           c.AsOf,
		DaysUntilStale: rem,
		NearStale:      near,
		Stale:          stale,
	}
	switch {
	case stale:
		status.WarningBanner = fmt.Sprintf("Price card %s (as_of %s) has expired and is no longer eligible for managed routing.", c.Provider, c.AsOf)
	case near:
		status.WarningBanner = fmt.Sprintf("Price card %s (as_of %s) expires in %d days; re-verify and refresh before 90-day cutoff.", c.Provider, c.AsOf, rem)
	}
	return status
}

// Snapshot is the card as providerID's catalog at now. A model with prices
// that bill a call is priced and has one endpoint on the card's upstream,
// unless the card is stale or the row is explicitly marked price_certified:
// false. Stale models keep their prices for display, marked stale_price, with
// no endpoint; uncertified rows keep their prices for inspection, marked
// unpriced, with no endpoint. Any other model is listed unpriced.
// The fetch time is now, the time the card was read; its own age is the
// as_of date.
func (c *PriceCard) Snapshot(providerID string, now time.Time) *catalog.Snapshot {
	stale := c.Stale(now)
	collection := c.DataCollection
	if collection == "" {
		collection = catalog.DataCollectionUnknown
	}
	snap := &catalog.Snapshot{ProviderID: providerID, Source: catalog.OriginPriceCard,
		CatalogSource: catalog.SourcePriceCard, FetchedAt: now, Models: make(map[string]*catalog.Model, len(c.Models))}
	for _, item := range c.Models {
		m := &catalog.Model{ID: item.ID, Name: item.Name, Mode: item.Mode, Canonical: strings.ToLower(item.Canonical),
			ContextLength: item.ContextLength, MaxOutputTokens: item.MaxOutput, SupportedParameters: item.SupportedParameters}
		if item.Modalities != nil {
			m.InputModalities, m.OutputModalities = item.Modalities.Input, item.Modalities.Output
		}
		snap.Models[item.ID] = m
		mode := m.EffectiveMode()
		if item.Prices == nil || !item.Prices.completeForMode(mode) || !item.Prices.catalogPrices().BillsMode(mode, catalog.SourcePriceCard) {
			m.Unpriced = true
			continue
		}
		m.Prices = item.Prices.catalogPrices()
		if item.PriceCertified != nil && !*item.PriceCertified {
			m.Unpriced = true
			continue
		}
		if stale {
			m.StalePrice = true
			continue
		}
		m.Endpoints = []catalog.Endpoint{{
			ID:               catalog.EndpointID(catalog.SourcePriceCard, c.UpstreamSlug, item.ID),
			Name:             item.Name,
			Source:           catalog.SourcePriceCard,
			UpstreamProvider: c.UpstreamSlug,
			UpstreamFeeBps:   c.UpstreamFeeBps,
			Tag:              c.UpstreamSlug,
			Regions:          c.Regions,
			ContextLength:    item.ContextLength,
			MaxCompletion:    item.MaxOutput,
			Prices:           m.Prices,
			SupportedParams:  item.SupportedParameters,
			ZDR:              c.ZDR,
			DataCollection:   collection,
		}}
	}
	return snap
}

func (p *CardPrices) catalogPrices() catalog.Prices {
	return catalog.Prices{
		Prompt: float64(p.Prompt), Completion: float64(p.Completion), CacheRead: float64(p.CacheRead),
		CacheWrite: float64(p.CacheWrite), Request: float64(p.Request), Image: float64(p.Image), Audio: float64(p.Audio),
	}
}
