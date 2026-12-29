package modeldb

import (
	"encoding/json"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Prices is everything the model database knows about what one model
// charges: its price card (per token, per request, per image) and the
// per-unit prices of the audio and rerank endpoints, which a card has no
// line for.
type Prices struct {
	Card models.PriceCard
	// PerCharacter is speech input, in USD per character of text.
	PerCharacter float64
	// PerSecond is transcription input, in USD per second of audio.
	PerSecond float64
	// PerQuery is rerank, in USD per search unit (or per query when the
	// provider reports no units).
	PerQuery float64
	// ID is the entry the prices were read from, and Qualified whether it
	// is the provider's own "<provider>/<model>" entry, where a managed
	// provider's catalog files its models.
	ID        string
	Qualified bool
}

// Prices returns model's prices as providerID serves it: the provider's own
// "<provider>/<model>" entry first, then (for a preset id the database files
// under another prefix, DBPrefix) its "together_ai/<model>"-style entry, then
// the model's general entry (an aggregator's price for "vendor/model" is not
// the vendor's direct price). An entry with no price at all does not count.
//
// The provider's entry is read under the exact key, even for a model that
// already carries the provider's prefix: Perplexity's Agent API names its own
// Sonar "perplexity/sonar", and the table files the Agent API's rate under
// "perplexity/perplexity/sonar", apart from the legacy Sonar API's
// "perplexity/sonar".
//
// A provider is never priced from an entry that lists it as an unsourced
// fallback, and a known vendor never from another vendor's entry, unless the
// table files that entry under the provider's own vendor (entryVendor folds
// the table's sub-provider names, so Vertex AI's "vertex_ai-language-models"
// entries price "vertex"). A model named with the provider's own vendor
// prefix ("google/gemini-3.6-flash" on "gemini") is priced as the bare model.
// An id with no entry of its own falls back as Get does (first segment
// stripped, else the last segment, for a Bedrock inference-profile ARN), and
// the entry found counts only when it is the provider's own vendor's. With no
// provider, only the exact entry counts.
//
// A scheduled entry is priced at the prices in force now.
func (db *ModelDB) Prices(providerID, model string) (Prices, bool) {
	return db.PricesAt(providerID, model, Now())
}

// PricesAt is Prices at the prices in force at at. The entry is found
// undated; only the prices it hands out are dated.
func (db *ModelDB) PricesAt(providerID, model string, at time.Time) (Prices, bool) {
	if db == nil {
		return Prices{}, false
	}
	if row, ok := db.connectionRow(model, providerID, ""); ok {
		return pricesOf(db.datedInfo(db.models[row], at), providerID)
	}
	if providerID != "" {
		if info, ok := db.models[providerID+"/"+model]; ok {
			if p, ok := pricesOf(db.datedInfo(info, at), providerID); ok {
				return p, true
			}
			return Prices{}, false
		}
		if prefix := DBPrefix(providerID); prefix != providerID {
			if info, ok := db.models[prefix+"/"+model]; ok {
				if p, ok := pricesOf(db.datedInfo(info, at), providerID); ok {
					return p, true
				}
				return Prices{}, false
			}
		}
	}
	exact, hasExact := db.models[model]
	if hasExact && !isUnsourcedFallbackProvider(exact, providerID) {
		return pricesOf(db.datedInfo(exact, at), providerID)
	}
	if providerID == "" {
		return Prices{}, false
	}
	if vendor, bare, ok := strings.Cut(model, "/"); ok && bare != "" && providerVendor(vendor) == providerVendor(providerID) {
		if p, ok := db.PricesAt(providerID, bare, at); ok {
			return p, true
		}
	}
	if hasExact {
		return Prices{}, false
	}
	if info, ok := db.strippedEntry(model); ok && isOwnVendorEntry(info, providerID) {
		return pricesOf(db.datedInfo(info, at), providerID)
	}
	return Prices{}, false
}

// strippedEntry is the entry Get falls back to for an id with no entry of its
// own: the id without its first segment ("openai/gpt-4o" -> "gpt-4o"), else
// its last segment, for a Bedrock inference-profile ARN
// ("arn:aws:bedrock:...:inference-profile/us.anthropic.claude-haiku-4-5-20251001-v1:0").
func (db *ModelDB) strippedEntry(model string) (*ModelInfo, bool) {
	if i := strings.IndexByte(model, '/'); i >= 0 {
		if info, ok := db.models[model[i+1:]]; ok {
			return info, true
		}
	}
	if i := strings.LastIndexByte(model, '/'); i >= 0 && i < len(model)-1 {
		if info, ok := db.models[model[i+1:]]; ok {
			return info, true
		}
	}
	return nil, false
}

var knownCatalogVendors = map[string]bool{
	"anthropic":    true,
	"azure":        true,
	"bedrock":      true,
	"cohere":       true,
	"deepseek":     true,
	"fireworks":    true,
	"fireworks_ai": true,
	"gemini":       true,
	"google":       true,
	"groq":         true,
	"mistral":      true,
	"openai":       true,
	"openrouter":   true,
	"perplexity":   true,
	"together":     true,
	"together_ai":  true,
	"vercel":       true,
	"vertex":       true,
	"vertex_ai":    true,
	"x-ai":         true,
	"xai":          true,
}

// tableVendorAliases are table provider names that file a known vendor's own
// prices under a name that does not start with the vendor's prefix.
var tableVendorAliases = map[string]string{
	"text-completion-openai": "openai",
}

// catalogVendorPrefixes are the known vendors' table prefixes (DBPrefix),
// longest first.
var catalogVendorPrefixes = func() []string {
	seen := map[string]bool{}
	var out []string
	for id := range knownCatalogVendors {
		if p := DBPrefix(id); !seen[p] {
			seen[p] = true
			out = append(out, p)
		}
	}
	slices.SortFunc(out, func(a, b string) int {
		if len(a) != len(b) {
			return len(b) - len(a)
		}
		return strings.Compare(a, b)
	})
	return out
}()

// providerVendor is the table prefix a provider id's own models are filed
// under ("vertex" -> "vertex_ai").
func providerVendor(providerID string) string {
	return DBPrefix(strings.ToLower(providerID))
}

// entryVendor is the vendor whose own price a table entry's provider name
// states. The table files a vendor's prices under sub-provider names, which
// fold into the vendor: "vertex_ai-language-models", "vertex_ai-embedding-models"
// and every other "vertex_ai-*" name are Vertex AI's, "cohere_chat" Cohere's,
// "bedrock_mantle" Bedrock's, "azure_text" Azure's, "fireworks_ai-embedding-models"
// Fireworks', "vercel_ai_gateway" Vercel's and "text-completion-openai" OpenAI's.
func entryVendor(provider string) string {
	v := providerVendor(normalizeProvider(strings.ToLower(provider)))
	if alias, ok := tableVendorAliases[v]; ok {
		return alias
	}
	for _, prefix := range catalogVendorPrefixes {
		if strings.HasPrefix(v, prefix+"-") || strings.HasPrefix(v, prefix+"_") {
			return prefix
		}
	}
	return v
}

// isUnsourcedFallbackProvider reports whether info's price is not
// providerID's own: info is not filed under the provider's vendor and either
// lists the provider as an unsourced fallback, or the provider is a known
// vendor.
func isUnsourcedFallbackProvider(info *ModelInfo, providerID string) bool {
	if providerID == "" || info == nil {
		return false
	}
	vendor := providerVendor(providerID)
	// The table's own provider wins over a fallback list a frontier spec laid
	// over its entry: Vertex AI's "gemini-2.5-flash" is Vertex's own price
	// even though the Gemini spec lists "vertex" as a fallback.
	if info.Provider != "" && entryVendor(info.Provider) == vendor {
		return false
	}
	for _, fallback := range info.FallbackProviders {
		if fallback == providerID || providerVendor(fallback) == vendor {
			return true
		}
	}
	if info.Provider != "" && entryVendor(info.Provider) != vendor && knownCatalogVendors[strings.ToLower(providerID)] {
		return true
	}
	return false
}

// isSourcedEntry reports whether info's prices belong to provider (or its price
// table) rather than borrowing another vendor's fallback entry. A database that
// lends list prices (WithListPrices), or prices prepaid keys (ForPrepaidKeys),
// says yes to each entry.
func (db *ModelDB) isSourcedEntry(info *ModelInfo, key, model, provider, table string) bool {
	if info == nil || provider == "" {
		return true
	}
	if db != nil && (db.listPrices || db.prepaid || db.priceOverridden[key] || db.priceOverridden[info.ID] || db.priceOverridden[model]) {
		return true
	}
	// Preserve exact non-catalog-vendor prefixed models declared explicitly with
	// no fallback claim (e.g. "coralbricks/glm-5.3-fast" on an openai-format provider).
	if info.ID == model && info.Provider != "" && strings.HasPrefix(model, info.Provider+"/") &&
		!knownCatalogVendors[strings.ToLower(info.Provider)] && len(info.FallbackProviders) == 0 {
		return true
	}
	if table != "" && info.Provider != "" && entryVendor(info.Provider) == entryVendor(table) {
		return !isUnsourcedFallbackProvider(info, table)
	}
	if isUnsourcedFallbackProvider(info, provider) {
		return false
	}
	if table != "" && isUnsourcedFallbackProvider(info, table) {
		return false
	}
	return true
}

// PricedByFetchedList reports whether the price list that the gateway fetched prices
// model, under a name by which provider's models are looked up. It is false for a price
// that only the bundled list states.
func (db *ModelDB) PricedByFetchedList(provider, model string) bool {
	if db == nil {
		return false
	}
	names := []string{provider + "/" + model, DBPrefix(provider) + "/" + model, model}
	if i := strings.IndexByte(model, '/'); i >= 0 {
		names = append(names, model[i+1:], model[strings.LastIndexByte(model, '/')+1:])
	}
	for _, name := range names {
		if db.fetched[name] {
			return true
		}
	}
	return false
}

// PriceSetInConfig reports whether the operator's config sets a price for model, bare
// or under the provider's name or its prefix in the price list.
func (db *ModelDB) PriceSetInConfig(provider, model string) bool {
	return db != nil && (db.priceOverridden[model] || db.priceOverridden[provider+"/"+model] || db.priceOverridden[DBPrefix(provider)+"/"+model])
}

// WithSourcedPricing returns info with Pricing cleared when info comes from an
// unsourced cross-vendor fallback rather than provider's own price table.
// Capabilities, limits, and deprecation metadata stay intact.
func (db *ModelDB) WithSourcedPricing(info *ModelInfo, key, model, provider, table string) *ModelInfo {
	if info == nil || db == nil || !info.Pricing.HasPricing() || db.isSourcedEntry(info, key, model, provider, table) {
		return info
	}
	cpy := *info
	cpy.Pricing = PricingInfo{}
	return &cpy
}

// isOwnVendorEntry reports whether info is filed under providerID's own
// vendor and does not list it as an unsourced fallback.
func isOwnVendorEntry(info *ModelInfo, providerID string) bool {
	if providerID == "" || info == nil || info.Provider == "" {
		return false
	}
	return entryVendor(info.Provider) == providerVendor(providerID) && !isUnsourcedFallbackProvider(info, providerID)
}

// pricesOf is info's prices. A dated entry's reasoning price is its row's.
func pricesOf(info *ModelInfo, providerID string) (Prices, bool) {
	ext := extFor(info)
	cw := ext.CacheWrite
	if info.Pricing.writeRate != nil && *info.Pricing.writeRate > 0 {
		cw = *info.Pricing.writeRate
	}
	p := Prices{
		Card: models.PriceCard{
			Prompt:     info.Pricing.InputPerToken,
			Completion: info.Pricing.OutputPerToken,
			CacheRead:  info.Pricing.CachedInputPerToken,
			CacheWrite: cw,
			Request:    ext.Request,
			Image:      nonTokenPrice(info.Pricing.OutputPerImage, info.Pricing.outputPerImageSet, ext.PerImage),
			Reasoning:  firstPositive(info.Pricing.reasoningRate, ext.Reasoning),
			Source:     models.PriceSourceModelDB,
		},
		PerCharacter: firstPositive(info.Pricing.InputPerCharacter, ext.PerCharacter),
		PerSecond:    firstPositive(info.Pricing.InputPerSecond, ext.PerSecond),
		PerQuery:     nonTokenPrice(info.Pricing.InputPerQuery, info.Pricing.inputPerQuerySet, ext.PerQuery),
		ID:           info.ID,
		Qualified:    providerID != "" && strings.HasPrefix(info.ID, providerID+"/"),
	}
	p.Card.InputImage = p.Card.Image > 0 && !info.Pricing.outputPerImageSet && info.Pricing.OutputPerImage == 0
	p.Card.AlsoInputImage = p.Card.Image > 0 && !p.Card.InputImage && firstPositive(info.Pricing.InputPerImage, ext.PerImage) > 0
	c := p.Card
	priced := c.Prompt > 0 || c.Completion > 0 || c.Request > 0 || c.Image > 0 ||
		p.PerCharacter > 0 || p.PerSecond > 0 || p.PerQuery > 0
	return p, priced
}

// ImagePrice returns what one image of size ("1024x1024") and quality
// ("standard", "hd", "low"...) costs from model: the size- and
// quality-specific entry when the model has one, else its flat per-image
// price. An empty quality tries the unqualified size, then "standard".
func (db *ModelDB) ImagePrice(model, size, quality string) (float64, bool) {
	if db == nil {
		return 0, false
	}
	info, ok := db.Get(model)
	if !ok {
		return 0, false
	}
	if info.Pricing.outputPerImageSet {
		price := nonTokenPrice(info.Pricing.OutputPerImage, true, 0)
		return price, price > 0
	}
	if w, h, ok := parseImageSizeStrings(size); ok {
		qualities := []string{quality, ""}
		if quality == "" {
			qualities = []string{"", "standard"}
		}
		for _, q := range qualities {
			for _, key := range imageSizeKeys(info.ID, w+"-x-"+h, q) {
				if e, ok := bundledExt()[key]; ok {
					if price := e.imagePrice(pixels(w, h)); price > 0 {
						return price, true
					}
				}
			}
		}
	}
	if price := firstPositive(info.Pricing.OutputPerImage, extFor(info).PerImage); price > 0 {
		return price, true
	}
	return 0, false
}

// OCRPrices returns model's OCR prices as providerID serves it, in USD per
// processed page and per annotated page: the provider's own
// "<provider>/<model>" entry first, then the model as given. It reads the
// configured entries before the bundled extensions (the bundled model
// database omits OCR rows with no token price). ok is false when neither
// entry has a per-page price (ratified V3 R1).
func (db *ModelDB) OCRPrices(providerID, model string) (perPage, annotationPerPage float64, ok bool) {
	if db == nil {
		return 0, 0, false
	}
	keys := []string{model}
	if providerID != "" && !strings.HasPrefix(model, providerID+"/") {
		keys = []string{providerID + "/" + model, model}
	}
	// Configured prices win even over a provider-qualified bundled default.
	for _, key := range keys {
		if info, found := db.models[key]; found && (info.Pricing.perPageSet || info.Pricing.PerPage != 0) {
			price := nonTokenPrice(info.Pricing.PerPage, true, 0)
			if price == 0 {
				return 0, 0, false
			}
			return price, bundledExt()[key].AnnotationPerPage, true
		}
	}
	for _, key := range keys {
		if e, found := bundledExt()[key]; found && e.PerPage > 0 {
			return e.PerPage, e.AnnotationPerPage, true
		}
	}
	return 0, 0, false
}

// imageSizeKeys are where litellm files a size-specific image price:
// "<quality>/<w>-x-<h>/<model>", or for a provider-prefixed model
// "<provider>/<quality>/<w>-x-<h>/<model>". An empty quality is left out.
func imageSizeKeys(id, dims, quality string) []string {
	mid := dims
	if quality != "" {
		mid = quality + "/" + dims
	}
	keys := []string{mid + "/" + id}
	if i := strings.IndexByte(id, '/'); i > 0 {
		keys = append(keys, id[:i]+"/"+mid+"/"+id[i+1:])
	}
	return keys
}

func parseImageSizeStrings(size string) (w, h string, ok bool) {
	w, h, ok = strings.Cut(strings.ToLower(strings.TrimSpace(size)), "x")
	if !ok || !allDigits(w) || !allDigits(h) {
		return "", "", false
	}
	return w, h, true
}

func allDigits(s string) bool {
	if s == "" {
		return false
	}
	for _, r := range s {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

func pixels(w, h string) float64 {
	return float64(atoiDigits(w)) * float64(atoiDigits(h))
}

func atoiDigits(s string) int {
	n := 0
	for _, r := range s {
		n = n*10 + int(r-'0')
	}
	return n
}

func firstPositive(vs ...float64) float64 {
	for _, v := range vs {
		if v > 0 {
			return v
		}
	}
	return 0
}

// extPricing is the part of a bundled litellm entry PricingInfo does not
// carry. baseIn and baseOut are the entry's own token prices: an extension
// applies to a model entry only while its token prices still match, so a
// catalog or override entry that replaced the bundled one never inherits the
// bundled cache-write or request rate.
type extPricing struct {
	baseIn, baseOut float64

	CacheWrite   float64 `json:"cache_creation_input_token_cost"`
	Reasoning    float64 `json:"output_cost_per_reasoning_token"`
	Request      float64 `json:"input_cost_per_request"`
	PerImage     float64 `json:"input_cost_per_image"`
	OutPerImage  float64 `json:"output_cost_per_image"`
	PerPixel     float64 `json:"input_cost_per_pixel"`
	PerCharacter float64 `json:"input_cost_per_character"`
	PerSecond    float64 `json:"input_cost_per_second"`
	PerQuery     float64 `json:"input_cost_per_query"`
	// PerPage and AnnotationPerPage are OCR's per processed page and per
	// annotated page prices (ratified V3 R1).
	PerPage           float64 `json:"ocr_cost_per_page"`
	AnnotationPerPage float64 `json:"annotation_cost_per_page"`
}

func (e extPricing) imagePrice(px float64) float64 {
	return firstPositive(e.PerImage, e.OutPerImage, e.PerPixel*px)
}

func (e extPricing) empty() bool {
	return e.CacheWrite == 0 && e.Reasoning == 0 && e.Request == 0 && e.PerImage == 0 &&
		e.OutPerImage == 0 && e.PerPixel == 0 && e.PerCharacter == 0 && e.PerSecond == 0 && e.PerQuery == 0 &&
		e.PerPage == 0 && e.AnnotationPerPage == 0
}

// extFor returns info's bundled extension, or none when info is not the
// bundled entry it shares an id with. A dated copy is matched by the stored
// entry it was made from: its dated token prices no longer equal the bundled
// base, and its extension must not be dropped for that.
func extFor(info *ModelInfo) extPricing {
	if info.undated != nil {
		info = info.undated
	}
	ext := bundledExt()
	if e, ok := ext[info.ID]; ok && e.baseIn == info.Pricing.InputPerToken && e.baseOut == info.Pricing.OutputPerToken {
		return e
	}
	if _, bare, ok := strings.Cut(info.ID, "/"); ok {
		if e, ok := ext[bare]; ok && e.baseIn == info.Pricing.InputPerToken && e.baseOut == info.Pricing.OutputPerToken {
			return e
		}
	}
	return extPricing{}
}

// bundledExt parses the extended prices out of the bundled litellm data
// once, on first use.
var bundledExt = sync.OnceValue(func() map[string]extPricing {
	ext, err := parseExtPricing(liteLLMData)
	if err != nil {
		slog.Warn("bundled litellm data has no readable extended prices", "error", err)
	}
	return ext
})

func parseExtPricing(data []byte) (map[string]extPricing, error) {
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(data, &raw); err != nil {
		return map[string]extPricing{}, err
	}
	out := make(map[string]extPricing)
	for key, entry := range raw {
		var e extPricing
		var base struct {
			In  float64 `json:"input_cost_per_token"`
			Out float64 `json:"output_cost_per_token"`
		}
		if json.Unmarshal(entry, &e) != nil || json.Unmarshal(entry, &base) != nil || e.empty() {
			continue
		}
		e.baseIn, e.baseOut = base.In, base.Out
		out[key] = e
	}
	return out, nil
}
