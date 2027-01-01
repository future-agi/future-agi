package modeldb

import (
	"cmp"
	"fmt"
	"reflect"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// ModelMode defines the type of model (chat, embedding, etc.).
type ModelMode string

const (
	ModeChat               ModelMode = "chat"
	ModeEmbedding          ModelMode = "embedding"
	ModeRealtime           ModelMode = "realtime" // the Realtime API: priced by tokens as chat, and no chat model
	ModeImageGeneration    ModelMode = "image_generation"
	ModeAudioTranscription ModelMode = "audio_transcription"
	ModeAudioSpeech        ModelMode = "audio_speech"
	ModeRerank             ModelMode = "rerank"
	ModeModeration         ModelMode = "moderation"
	ModeDecision           ModelMode = "decision"
	ModeOCR                ModelMode = "ocr"
	ModeVideoGeneration    ModelMode = "video_generation"
	ModeSearch             ModelMode = "search"
)

// ModelInfo contains all metadata for a single model.
type ModelInfo struct {
	ID                string          `json:"id"`
	Provider          string          `json:"provider"`
	Mode              ModelMode       `json:"mode"`
	MaxInputTokens    int             `json:"max_input_tokens"`
	MaxOutputTokens   int             `json:"max_output_tokens"`
	Pricing           PricingInfo     `json:"pricing"`
	Capabilities      CapabilityFlags `json:"capabilities"`
	DeprecationDate   string          `json:"deprecation_date,omitempty"`
	Regions           []string        `json:"regions,omitempty"`
	FallbackProviders []string        `json:"fallback_providers,omitempty"`

	// priceOverride is the config price override merged into Pricing. A
	// dated row in force replaces the token prices, so the override is laid
	// over the row again, field by field.
	priceOverride *PricingOverride
	// undated is the stored entry a dated copy was made from, whose prices
	// the bundled extended prices are matched against.
	undated *ModelInfo
	// copyOf is the id of the entry listUnderVendor made this one from.
	copyOf string
}

// ModelDB is an immutable, thread-safe model metadata database.
// Constructed once, swapped atomically on hot-reload.
type ModelDB struct {
	models     map[string]*ModelInfo
	declared   map[string]priceState // lookup-only index; never exposed by general catalogue operations
	byProvider map[string][]*ModelInfo
	// priceOverridden holds the ids whose price comes from a config override,
	// so a lookup across several names can rank an operator's price above a
	// bundled one (DecisionPricingAny).
	priceOverridden map[string]bool
	// own is this database without the managed providers' models (WithoutManaged).
	own *ModelDB
	// fetched holds the ids that the fetched or refreshed list prices
	// (PricedByFetchedList).
	fetched map[string]bool
	// listPrices lets a lookup for a provider answer another vendor's price
	// (WithListPrices).
	listPrices bool
	// byVendor are the databases of ServedBy, nil when no price in the config is
	// for one vendor only.
	byVendor map[string]*ModelDB

	// prepaid makes the lookups by provider answer what a prepaid key pays
	// (ForPrepaidKeys).
	prepaid bool
	// tableVendor is "gemini" or "vertex_ai" on a view for a connection with
	// that price table (OnTable).
	tableVendor string
}

var (
	cachedBundledDBOnce sync.Once
	cachedBundledDB     *ModelDB
)

// New creates a ModelDB from bundled data merged with config overrides.
func New(bundled map[string]*ModelInfo, overrides map[string]ModelOverride) *ModelDB {
	return NewWithExtra(bundled, nil, overrides)
}

// NewWithExtra is New with the managed providers' models, extra (withManaged). A model
// that BundledModels, or the table refreshed at runtime (BaseModels), states is
// free stays so, unless its entry in extra has a rate (statedPrice). New of a
// merged map would lose what is stated free.
func NewWithExtra(bundled, extra map[string]*ModelInfo, overrides map[string]ModelOverride) *ModelDB {
	// The legacy constructor also accepts an arbitrary replacement table. Do not
	// attach another catalogue's declarations to it.
	var zero priceDeclarations
	if base, declared := baseTable(); sameTable(bundled, base) {
		zero = declared
	}
	if sameTable(bundled, BundledModels) {
		if len(overrides) == 0 && len(extra) == 0 {
			cachedBundledDBOnce.Do(func() {
				cachedBundledDB = newWithZero(BundledModels, nil, bundledZero)
			})
			return cachedBundledDB
		}
		zero = bundledZero
	}
	return newManagedDB(bundled, extra, overrides, zero)
}

// newManagedDB is newWithZero with the managed providers' models over bundled,
// and keeps the database without them.
func newManagedDB(bundled, managed map[string]*ModelInfo, overrides map[string]ModelOverride, zero priceDeclarations) *ModelDB {
	named := vendorPrices(bundled, overrides, zero)
	own := withVendorPrices(bundled, overrides, zero, named)
	if len(managed) == 0 {
		return own
	}
	db := withVendorPrices(withManaged(bundled, managed), overrides, zero, named)
	db.own = own
	for vendor, view := range db.byVendor {
		view.own = own.byVendor[vendor]
	}
	return db
}

// WithoutManaged is db without the managed providers' models: the price table
// and the overrides alone.
func (db *ModelDB) WithoutManaged() *ModelDB {
	if db == nil || db.own == nil {
		return db
	}
	return db.own.OnTable(db.tableVendor)
}

// OnTable is db for a connection whose price table is table, so that lookups
// that are given no table know where the connection goes (connectionRow).
func (db *ModelDB) OnTable(table string) *ModelDB {
	vendor := providerVendor(table)
	if db == nil || (vendor != "gemini" && vendor != "vertex_ai") {
		return db
	}
	view := *db
	view.tableVendor = vendor
	return &view
}

// WithListPrices is db for a call on a customer's own key to a provider that db
// has no price of its own for: the lookups by provider then answer the list
// price of the model's vendor, which they refuse otherwise. Many models a known
// vendor serves for another have no price here (OpenAI's newest on Azure).
// Never price a managed call from it: that is billed on sourced prices only.
func (db *ModelDB) WithListPrices() *ModelDB {
	if db == nil {
		return nil
	}
	lent := *db
	lent.listPrices = true
	return &lent
}

func sameTable(a, b map[string]*ModelInfo) bool {
	return a != nil && reflect.ValueOf(a).Pointer() == reflect.ValueOf(b).Pointer()
}

func newWithZero(bundled map[string]*ModelInfo, overrides map[string]ModelOverride, zero priceDeclarations) *ModelDB {
	models := make(map[string]*ModelInfo, len(bundled)+len(overrides))

	// Deep-copy bundled data.
	for id, m := range bundled {
		cpy := *m
		cpy.ID = id
		// Only this build's overrides apply to the entry, never one an input
		// entry carries from an earlier build.
		cpy.priceOverride, cpy.undated = nil, nil
		if len(m.Regions) > 0 {
			cpy.Regions = make([]string, len(m.Regions))
			copy(cpy.Regions, m.Regions)
		}
		if len(m.FallbackProviders) > 0 {
			cpy.FallbackProviders = make([]string, len(m.FallbackProviders))
			copy(cpy.FallbackProviders, m.FallbackProviders)
		}
		models[id] = &cpy
	}

	// Apply overrides.
	priceOverridden := make(map[string]bool)
	for id, ov := range overrides {
		existing, ok := models[id]
		if !ok {
			// New model from override: capabilities not stated in the override
			// count as unstated (matching price-list rows), so a price-only
			// override does not reject tools, vision, or json_schema output.
			existing = &ModelInfo{
				ID: id,
				Capabilities: CapabilityFlags{
					FunctionCallingUnstated: true,
					VisionUnstated:          true,
					ResponseSchemaUnstated:  true,
				},
			}
			if rate := zero[id].readRate; ov.Pricing != nil && rate != nil {
				existing.Pricing.CachedInputPerToken = *rate
				existing.Pricing.cachedInputSet = true
			}
			models[id] = existing
		}
		mergeOverride(existing, ov)
		if ov.Pricing != nil {
			priceOverridden[id] = true
			po := *ov.Pricing
			existing.priceOverride = &po
		}
	}

	// Build provider index.
	byProvider := make(map[string][]*ModelInfo)
	for _, m := range models {
		byProvider[m.Provider] = append(byProvider[m.Provider], m)
	}
	for _, list := range byProvider {
		sort.Slice(list, func(i, j int) bool { return list[i].ID < list[j].ID })
	}

	declared := make(map[string]priceState, len(zero))
	for key, d := range zero {
		declared[key] = d.state
	}
	for key, ov := range overrides {
		d, known := zero[key]
		if !known && ov.Mode != "" && mapMode(ov.Mode) != ModeChat && mapMode(ov.Mode) != ModeEmbedding && mapMode(ov.Mode) != ModeRealtime {
			declared[key] = priceUnknown
		} else if ov.Pricing != nil && (known || bundled[key] == nil) {
			declared[key] = declaredPrice(d.raw, ov.Pricing)
		}
	}
	return &ModelDB{models: models, byProvider: byProvider, priceOverridden: priceOverridden, declared: declared}
}

// Get returns model info by ID. Tries exact match, then strips "provider/"
// prefix, then falls back to the last path segment (for Bedrock-style
// "bedrock/arn:…/inference-profile/<model>" identifiers). A scheduled id's
// entry is a copy carrying the prices in force now; the stored entry is
// never changed.
func (db *ModelDB) Get(id string) (*ModelInfo, bool) {
	return db.getAt(id, Now())
}

// getAt is Get with the prices in force at at.
func (db *ModelDB) getAt(id string, at time.Time) (*ModelInfo, bool) {
	m, ok := db.get(id)
	if !ok {
		return nil, false
	}
	return db.datedInfo(m, at), true
}

// get is the stored entry Get finds, undated. Code that only checks an
// entry's presence or id, or must write to it, reads this.
func (db *ModelDB) get(id string) (*ModelInfo, bool) {
	if m, ok := db.models[id]; ok {
		return m, true
	}
	// Try stripping provider prefix: "openai/gpt-4o" → "gpt-4o"
	if idx := strings.IndexByte(id, '/'); idx >= 0 {
		if m, ok := db.models[id[idx+1:]]; ok {
			return m, true
		}
	}
	// Fallback: last path segment — handles Bedrock inference-profile ARNs
	// like "bedrock/arn:aws:bedrock:…:inference-profile/us.anthropic.claude-haiku-4-5-20251001-v1:0"
	if idx := strings.LastIndexByte(id, '/'); idx >= 0 && idx < len(id)-1 {
		if m, ok := db.models[id[idx+1:]]; ok {
			return m, true
		}
	}
	return nil, false
}

// StatedFree consults exact entries only, after monetary lookups have missed.
// A provider-specific declaration (including a non-free one) wins over a
// bare key. Never strip a namespace or use a different entry's final segment.
func (db *ModelDB) StatedFree(model, provider, table string) bool {
	state, _ := db.statedPriceKey(model, provider, table)
	return state == priceFree
}

// StatedFreeKey reports whether model is stated free and returns the exact
// catalogue key that supplied the free declaration.
func (db *ModelDB) StatedFreeKey(model, provider, table string) (string, bool) {
	state, key := db.statedPriceKey(model, provider, table)
	if state != priceFree {
		return "", false
	}
	return key, true
}

// StatedFreeForProvider reports whether model has an explicit price override
// on the bare key or a free declaration under provider, table, or its mapped
// table prefix. Unlike StatedFree, it does not fall back to an unoverridden
// bare bundled entry belonging to another vendor (used for customer-chosen
// deployment names such as Azure deployments).
func (db *ModelDB) StatedFreeForProvider(model, provider, table string) (string, bool) {
	if model == "" {
		return "", false
	}
	if db.priceOverridden[model] && !strings.Contains(model, "/") {
		if m := db.models[model]; m != nil && m.Pricing.HasRate() {
			return "", false
		}
		if db.declared[model] == priceFree {
			return model, true
		}
		return "", false
	}
	for _, name := range []string{provider, table, tableProviderNames[provider]} {
		if name == "" {
			continue
		}
		key := name + "/" + model
		if m := db.models[key]; m != nil {
			if m.Pricing.HasRate() {
				return "", false
			}
			if db.declared[key] == priceFree {
				return key, true
			}
			return "", false
		}
		if state, exists := db.declared[key]; exists {
			if state == priceFree {
				return key, true
			}
			return "", false
		}
	}
	if strings.Contains(model, "/") {
		state, key := db.statedPriceKey(model, provider, table)
		if state == priceFree {
			return key, true
		}
	}
	return "", false
}

// StatedNonzero includes catalogue declarations excluded from the monetary
// table, such as a zero-token model with a per-image rate.
func (db *ModelDB) StatedNonzero(model, provider, table string) bool {
	state, _ := db.statedPriceKey(model, provider, table)
	return state == priceNonzero
}

func (db *ModelDB) statedPriceKey(model, provider, table string) (priceState, string) {
	// Do not look past an exact key already selected in the monetary table.
	if key := db.PriceKey(model, provider, table); db.models[key] != nil {
		if db.models[key].Pricing.HasRate() {
			return priceNonzero, key
		}
		return db.declared[key], key
	}
	for _, name := range []string{provider, table, tableProviderNames[provider]} {
		if name == "" {
			continue
		}
		key := name + "/" + model
		if state, exists := db.declared[key]; exists || db.models[key] != nil {
			return state, key
		}
	}
	return db.declared[model], model
}

// StatedNonzeroExact checks only the exact selected key (without prefix
// stripping) for a nonzero declaration, so a bare non-token rate does not
// suppress an exact qualified free declaration.
func (db *ModelDB) StatedNonzeroExact(model, provider, table string) bool {
	if model == "" {
		return false
	}
	if key := db.PriceKey(model, provider, table); db.models[key] != nil {
		if db.models[key].Pricing.HasRate() {
			return true
		}
		return db.declared[key] == priceNonzero
	}
	for _, name := range []string{provider, table, tableProviderNames[provider]} {
		if name == "" {
			continue
		}
		key := name + "/" + model
		if state, exists := db.declared[key]; exists || db.models[key] != nil {
			return state == priceNonzero
		}
	}
	return db.declared[model] == priceNonzero
}

// PriceKey is the key the price table lists a model under.
//
// The table keys many models by provider, as "mistral/mistral-ocr-latest" or
// "perplexity/sonar", while a request names the bare model, and a lookup
// strips a provider prefix but never adds one.
//
// A provider that resells other vendors' models names them with the vendor's
// prefix, as Perplexity's "google/gemini-3.6-flash". The lookup would strip
// that to the vendor's own price, so the provider's entry
// ("perplexity/google/gemini-3.6-flash") is tried first.
//
// table is the name the provider states for itself, which its ID need not
// match: the table lists new Gemini models only under "gemini/" and
// "vertex_ai/", and a Gemini provider may be named "vertex_ai_global".
//
// The order is: a bare model the config prices explicitly; then the
// provider's own exactly listed "<provider>/<model>" (or "<table>/<model>");
// then the model as given. A reseller with its own entry (GitHub Copilot's
// "github_copilot/gemini-3.7-flash") is priced at it, not at the vendor's
// bare price, even when the two differ.
func (db *ModelDB) PriceKey(model, provider, table string) string {
	if provider == "" || model == "" {
		return model
	}
	if db.priceOverridden[model] && !strings.Contains(model, "/") {
		return model
	}
	if db.prepaid {
		if db.models[model] != nil && !strings.Contains(model, "/") {
			return model
		}
	} else if row, ok := db.geminiRow(model, provider, table); ok {
		return row
	}
	for _, name := range db.priceNames(provider, table) {
		if name == "" {
			continue
		}
		if prefixed := name + "/" + model; db.listsExactly(prefixed) {
			return prefixed
		}
	}
	return model
}

// priceNames are the names that the price table can have provider's own entries
// under, some of them empty.
func (db *ModelDB) priceNames(provider, table string) []string {
	names := []string{provider, table, tableProviderNames[provider]}
	if db.prepaid {
		return names
	}
	return append(names, DBPrefix(provider))
}

// tableProviderNames spells a provider the way the price table keys it, where
// that differs from the gateway's name: "fireworks_ai/accounts/fireworks/models/glm-5p3".
var tableProviderNames = map[string]string{
	"fireworks": "fireworks_ai",
	"together":  "together_ai",
}

// listsExactly says whether the table has an entry under id itself, not
// under id with its prefix stripped.
func (db *ModelDB) listsExactly(id string) bool {
	m, ok := db.get(id)
	return ok && m.ID == id
}

var dottedClaudeVersion = regexp.MustCompile(`^((?:.*/)?(?:(?:[a-z0-9-]+\.)?anthropic\.)?claude-(?:(?:opus|sonnet|haiku|fable|mythos)-)?[0-9]+)\.([0-9]+(?:[-.:@][^/]*)?)$`)

// bedrockInferenceProfile matches a Bedrock inference-profile ARN, whose final
// path segment is the regional model ("…:inference-profile/us.anthropic.…").
var bedrockInferenceProfile = regexp.MustCompile(`^(?:bedrock/)?arn:aws[a-z-]*:bedrock:[^/]*:(?:application-)?inference-profile/[^/]+$`)

// GetPricing returns pricing info without making a price alias routable,
// with the prices in force now.
func (db *ModelDB) GetPricing(id string) (*PricingInfo, bool) {
	return db.GetPricingAt(id, Now())
}

// GetPricingAt is GetPricing with the prices in force at at.
func (db *ModelDB) GetPricingAt(id string, at time.Time) (*PricingInfo, bool) {
	return db.pricingForProviderAt(id, "", "", at)
}

// ProviderPricing returns pricing info for model served by provider (and its
// optional price table), refusing unsourced cross-vendor fallback entries,
// with the prices in force now.
func (db *ModelDB) ProviderPricing(model, provider, table string) (*PricingInfo, bool) {
	return db.ProviderPricingAt(model, provider, table, Now())
}

// ProviderPricingAt is ProviderPricing with the prices in force at at.
func (db *ModelDB) ProviderPricingAt(model, provider, table string, at time.Time) (*PricingInfo, bool) {
	if db == nil || (db.listPrices && db.StatedFree(model, provider, table)) {
		return nil, false
	}
	return db.pricingForProviderAt(model, provider, table, at)
}

// pricingForProviderAt finds the entry undated and dates only the pricing it
// returns, so no lookup step reads the clock. An unsourced cross-vendor
// fallback entry prices nothing.
func (db *ModelDB) pricingForProviderAt(model, provider, table string, at time.Time) (*PricingInfo, bool) {
	key := db.PriceKey(model, provider, table)
	if m, ok := db.get(key); ok {
		if db.isSourcedEntry(m, key, model, provider, table) {
			return db.pricingOf(m, at), true
		}
		return nil, false
	}
	if !strings.Contains(model, "claude-") || !strings.Contains(model, ".") {
		return nil, false
	}
	dashed := dottedClaudeVersion.ReplaceAllString(model, "${1}-${2}")
	if dashed == model || db.StatedFree(model, provider, table) {
		return nil, false
	}
	// The serving provider's own entry for the alternate spelling wins over a
	// bare one, as an operator's provider price must.
	for _, name := range db.priceNames(provider, table) {
		if name == "" {
			continue
		}
		prefixed := name + "/" + dashed
		if db.priceOverridden[dashed] && !strings.Contains(dashed, "/") && !db.priceOverridden[prefixed] {
			continue
		}
		if m := db.models[prefixed]; m != nil {
			if db.isSourcedEntry(m, prefixed, dashed, provider, table) {
				return db.pricingOf(m, at), true
			}
			return nil, false
		}
	}
	// A Bedrock inference profile checks any price set on the full profile
	// before falling back to its regional model, never to another provider
	// path's final segment.
	if bedrockInferenceProfile.MatchString(dashed) {
		for _, full := range []string{db.PriceKey(dashed, provider, table), dashed, strings.TrimPrefix(dashed, "bedrock/")} {
			if full == "" {
				continue
			}
			if m := db.models[full]; m != nil {
				if db.isSourcedEntry(m, full, dashed, provider, table) {
					return db.pricingOf(m, at), true
				}
				return nil, false
			}
		}
		regional := dashed[strings.LastIndexByte(dashed, '/')+1:]
		if m := db.models[regional]; m != nil && m.Provider == "bedrock" && db.isSourcedEntry(m, regional, regional, provider, table) {
			return db.pricingOf(m, at), true
		}
		return nil, false
	}
	key = db.PriceKey(dashed, provider, table)
	if m := db.models[key]; m != nil {
		if db.isSourcedEntry(m, key, dashed, provider, table) {
			return db.pricingOf(m, at), true
		}
		return nil, false
	}
	// Stripping a provider from an alternate spelling must not borrow a rate
	// from an unrelated provider.
	prefix, bare, ok := strings.Cut(key, "/")
	if m := db.models[bare]; ok && m != nil && m.Provider == prefix && db.isSourcedEntry(m, bare, dashed, provider, table) {
		return db.pricingOf(m, at), true
	}
	return nil, false
}

// GetCapabilities returns capability flags for a model.
func (db *ModelDB) GetCapabilities(id string) (*CapabilityFlags, bool) {
	m, ok := db.get(id)
	if !ok {
		return nil, false
	}
	return &m.Capabilities, true
}

// GetLimits returns the max input and output tokens for a model.
func (db *ModelDB) GetLimits(id string) (maxInput, maxOutput int, ok bool) {
	m, found := db.get(id)
	if !found {
		return 0, 0, false
	}
	return m.MaxInputTokens, m.MaxOutputTokens, true
}

// List returns all models sorted by ID, scheduled ones with the prices in
// force now.
func (db *ModelDB) List() []*ModelInfo {
	at := Now()
	result := make([]*ModelInfo, 0, len(db.models))
	for _, m := range db.models {
		result = append(result, db.datedInfo(m, at))
	}
	sort.Slice(result, func(i, j int) bool { return result[i].ID < result[j].ID })
	return result
}

// ListByProvider returns models for a specific provider, scheduled ones with
// the prices in force now. The index itself is never handed out.
func (db *ModelDB) ListByProvider(provider string) []*ModelInfo {
	stored := db.byProvider[provider]
	if stored == nil {
		return nil
	}
	at := Now()
	result := make([]*ModelInfo, len(stored))
	for i, m := range stored {
		result[i] = db.datedInfo(m, at)
	}
	return result
}

// ListByMode returns all models with the given mode, scheduled ones with the
// prices in force now.
func (db *ModelDB) ListByMode(mode ModelMode) []*ModelInfo {
	at := Now()
	var result []*ModelInfo
	for _, m := range db.models {
		if m.Mode == mode {
			result = append(result, db.datedInfo(m, at))
		}
	}
	sort.Slice(result, func(i, j int) bool { return result[i].ID < result[j].ID })
	return result
}

// Count returns the total number of models.
func (db *ModelDB) Count() int {
	return len(db.models)
}

// CalculateCost returns the cost for a given model and token counts.
// Returns 0, false if the model is not found or has no pricing.
func (db *ModelDB) CalculateCost(modelID string, inputTokens, outputTokens int, opts CostOptions) (float64, bool) {
	return db.CalculateProviderCost(modelID, "", "", inputTokens, outputTokens, opts)
}

// CalculateProviderCost retains the provider's price table when retrying a
// Claude alias. It prices at the prices in force now.
func (db *ModelDB) CalculateProviderCost(model, provider, table string, inputTokens, outputTokens int, opts CostOptions) (float64, bool) {
	return db.CalculateProviderCostAt(model, provider, table, inputTokens, outputTokens, opts, Now())
}

// CalculateProviderCostAt is CalculateProviderCost at the prices in force at at.
func (db *ModelDB) CalculateProviderCostAt(model, provider, table string, inputTokens, outputTokens int, opts CostOptions, at time.Time) (float64, bool) {
	price, ok := db.ProviderPricingAt(model, provider, table, at)
	if !ok || price.InputPerToken == 0 {
		return 0, false
	}
	if opts.ServiceTier != "" {
		tier, _ := price.AtServiceTier(opts.ServiceTier)
		price = &tier
	}
	return price.Calculate(inputTokens, outputTokens, opts), true
}

// AudioCost returns the cost of transcribing the given seconds of audio.
// Returns 0, false if the model is not found or has no per-second price.
func (db *ModelDB) AudioCost(modelID string, seconds float64) (float64, bool) {
	m, ok := db.Get(modelID)
	if !ok || m.Pricing.InputPerSecond == 0 {
		return 0, false
	}
	return seconds * m.Pricing.InputPerSecond, true
}

// CharacterCost returns the cost of synthesising the given number of characters.
// Returns 0, false if the model is not found or has no per-character price.
func (db *ModelDB) CharacterCost(modelID string, characters int) (float64, bool) {
	m, ok := db.Get(modelID)
	if !ok || m.Pricing.InputPerCharacter == 0 {
		return 0, false
	}
	return float64(characters) * m.Pricing.InputPerCharacter, true
}

// QueryCost returns the cost of the given number of queries, the unit rerank
// is billed in. Returns 0, false if the model has no per-query price.
func (db *ModelDB) QueryCost(modelID string, queries int) (float64, bool) {
	m, ok := db.Get(modelID)
	if !ok || m.Pricing.InputPerQuery == 0 {
		return 0, false
	}
	return float64(queries) * m.Pricing.InputPerQuery, true
}

// PageCost returns the cost of reading the given number of document pages.
// Returns 0, false if the model has no per-page price.
func (db *ModelDB) PageCost(modelID string, pages int) (float64, bool) {
	m, ok := db.Get(modelID)
	if !ok || m.Pricing.PerPage == 0 {
		return 0, false
	}
	return float64(pages) * m.Pricing.PerPage, true
}

// VideoCost returns the cost of generating the given seconds of video.
// Returns 0, false if the model has no per-second output price.
func (db *ModelDB) VideoCost(modelID string, seconds float64) (float64, bool) {
	m, ok := db.Get(modelID)
	if !ok || m.Pricing.OutputPerSecond == 0 {
		return 0, false
	}
	return seconds * m.Pricing.OutputPerSecond, true
}

// ImageCost returns the cost of n images generated at the given size and
// quality. The price table keys a model priced per pixel by quality and size,
// as "hd/1024-x-1024/dall-e-3", so those keys are tried first; then the
// model's own price per image. Returns 0, false if neither has a price.
//
// The keys are looked up exactly: Get would strip "1792-x-1024/" and answer
// with the model's flat price, half the real one at that size. A request that
// names no quality gets the API's default, standard.
func (db *ModelDB) ImageCost(modelID, size, quality string, n int) (float64, bool) {
	if n <= 0 {
		n = 1
	}
	if quality == "" {
		quality = "standard"
	}
	width, height, sized := parseImageSize(size)
	if sized {
		sizeKey := fmt.Sprintf("%d-x-%d", width, height)
		for _, key := range []string{quality + "/" + sizeKey + "/" + modelID, sizeKey + "/" + modelID} {
			m, ok := db.models[key]
			if !ok {
				continue
			}
			if perPixel := max(m.Pricing.InputPerPixel, m.Pricing.OutputPerPixel); perPixel > 0 {
				return perPixel * float64(width*height) * float64(n), true
			}
			if perImage := imagePrice(m); perImage > 0 {
				return perImage * float64(n), true
			}
		}
	}
	if m, ok := db.Get(modelID); ok {
		if perImage := imagePrice(m); perImage > 0 {
			return perImage * float64(n), true
		}
	}
	return 0, false
}

// ImageTokens are the tokens of an image call, as the gpt-image models report them.
type ImageTokens struct{ TextIn, ImageIn, TextOut, ImageOut int }

// ImageTokenCost returns the cost of an image call billed in tokens, as the gpt-image
// models are. It is 0, false for a model without a price per token of a made image, and for
// one with a price per image, which stands for all of it.
func (db *ModelDB) ImageTokenCost(modelID string, used ImageTokens) (float64, bool) {
	m, ok := db.Get(modelID)
	if !ok || m.Pricing.OutputPerImageToken <= 0 || m.Pricing.outputPerImageSet || imagePrice(m) > 0 {
		return 0, false
	}
	// A rate that the list does not state is that of the other kind of token.
	imageIn := cmp.Or(m.Pricing.InputPerImageToken, m.Pricing.InputPerToken)
	textOut := cmp.Or(m.Pricing.OutputPerToken, m.Pricing.OutputPerImageToken)
	return float64(used.TextIn)*m.Pricing.InputPerToken + float64(used.ImageIn)*imageIn +
		float64(used.TextOut)*textOut + float64(used.ImageOut)*m.Pricing.OutputPerImageToken, true
}

// imagePrice is a model's price for one generated image. The table states it
// as output_cost_per_image for most models and as input_cost_per_image for
// some OpenAI ones, dall-e-3 among them.
func imagePrice(m *ModelInfo) float64 {
	return max(m.Pricing.OutputPerImage, m.Pricing.InputPerImage)
}

// parseImageSize reads an image size such as "1024x1024".
func parseImageSize(size string) (width, height int, ok bool) {
	w, h, found := strings.Cut(size, "x")
	if !found {
		return 0, 0, false
	}
	width, errW := strconv.Atoi(w)
	height, errH := strconv.Atoi(h)
	if errW != nil || errH != nil || width <= 0 || height <= 0 {
		return 0, 0, false
	}
	return width, height, true
}

// ModelOverride defines config-level overrides for a model entry.
// Pointer fields are optional — nil means "don't override".
type ModelOverride struct {
	Provider        string           `yaml:"provider"`
	Mode            string           `yaml:"mode"`
	MaxInputTokens  *int             `yaml:"max_input_tokens"`
	MaxOutputTokens *int             `yaml:"max_output_tokens"`
	Pricing         *PricingOverride `yaml:"pricing"`
	Capabilities    *CapOverride     `yaml:"capabilities"`
	DeprecationDate string           `yaml:"deprecation_date"`
	Regions         []string         `yaml:"regions"`
}

// PricingOverride allows overriding individual pricing fields.
type PricingOverride struct {
	InputPerToken       *float64 `yaml:"input_per_token"`
	OutputPerToken      *float64 `yaml:"output_per_token"`
	CachedInputPerToken *float64 `yaml:"cached_input_per_token"`
	BatchInputPerToken  *float64 `yaml:"batch_input_per_token"`
	BatchOutputPerToken *float64 `yaml:"batch_output_per_token"`
	InputPerSecond      *float64 `yaml:"input_per_second"`
	InputPerCharacter   *float64 `yaml:"input_per_character"`
	InputPerQuery       *float64 `yaml:"input_per_query"`
	PerPage             *float64 `yaml:"per_page"`
	OutputPerImage      *float64 `yaml:"output_per_image"`
	OutputPerSecond     *float64 `yaml:"output_per_second"`
}

// CapOverride allows overriding individual capability flags.
type CapOverride struct {
	FunctionCalling   *bool `yaml:"function_calling"`
	ParallelToolCalls *bool `yaml:"parallel_tool_calls"`
	Vision            *bool `yaml:"vision"`
	AudioInput        *bool `yaml:"audio_input"`
	AudioOutput       *bool `yaml:"audio_output"`
	PDFInput          *bool `yaml:"pdf_input"`
	Streaming         *bool `yaml:"streaming"`
	ResponseSchema    *bool `yaml:"response_schema"`
	SystemMessages    *bool `yaml:"system_messages"`
	PromptCaching     *bool `yaml:"prompt_caching"`
	Reasoning         *bool `yaml:"reasoning"`
}

func mergeOverride(m *ModelInfo, ov ModelOverride) {
	if ov.Provider != "" {
		m.Provider = ov.Provider
	}
	if ov.Mode != "" {
		m.Mode = ModelMode(ov.Mode)
	}
	if ov.MaxInputTokens != nil {
		m.MaxInputTokens = *ov.MaxInputTokens
	}
	if ov.MaxOutputTokens != nil {
		m.MaxOutputTokens = *ov.MaxOutputTokens
	}
	if ov.DeprecationDate != "" {
		m.DeprecationDate = ov.DeprecationDate
	}
	if len(ov.Regions) > 0 {
		m.Regions = ov.Regions
	}

	if p := ov.Pricing; p != nil {
		if p.InputPerToken != nil || p.OutputPerToken != nil || p.CachedInputPerToken != nil {
			// Overrides apply at every context length and service tier, without modifying the shared catalogue.
			m.Pricing.serviceTiers = nil
			m.Pricing.tiers = append([]promptTier(nil), m.Pricing.tiers...)
			for i := range m.Pricing.tiers {
				t := &m.Pricing.tiers[i]
				if p.InputPerToken != nil {
					t.Input = nil
				}
				if p.OutputPerToken != nil {
					t.Output = nil
				}
				if p.CachedInputPerToken != nil {
					t.Read = nil
				}
			}
		}
		if p.InputPerToken != nil {
			m.Pricing.InputPerToken = *p.InputPerToken
		}
		if p.OutputPerToken != nil {
			m.Pricing.OutputPerToken = *p.OutputPerToken
		}
		if p.CachedInputPerToken != nil {
			m.Pricing.CachedInputPerToken = *p.CachedInputPerToken
			m.Pricing.cachedInputSet = true
		}
		if p.BatchInputPerToken != nil {
			m.Pricing.BatchInputPerToken = *p.BatchInputPerToken
		}
		if p.BatchOutputPerToken != nil {
			m.Pricing.BatchOutputPerToken = *p.BatchOutputPerToken
		}
		if p.InputPerSecond != nil {
			m.Pricing.InputPerSecond = *p.InputPerSecond
		}
		if p.InputPerCharacter != nil {
			m.Pricing.InputPerCharacter = *p.InputPerCharacter
		}
		if p.InputPerQuery != nil {
			m.Pricing.InputPerQuery = *p.InputPerQuery
			m.Pricing.inputPerQuerySet = true
		}
		if p.PerPage != nil {
			m.Pricing.PerPage = *p.PerPage
			m.Pricing.perPageSet = true
		}
		if p.OutputPerImage != nil {
			m.Pricing.OutputPerImage = *p.OutputPerImage
			m.Pricing.outputPerImageSet = true
		}
		if p.OutputPerSecond != nil {
			m.Pricing.OutputPerSecond = *p.OutputPerSecond
		}
	}

	if c := ov.Capabilities; c != nil {
		if c.FunctionCalling != nil {
			m.Capabilities.FunctionCalling = *c.FunctionCalling
			m.Capabilities.FunctionCallingUnstated = false
		}
		if c.ParallelToolCalls != nil {
			m.Capabilities.ParallelToolCalls = *c.ParallelToolCalls
		}
		if c.Vision != nil {
			m.Capabilities.Vision = *c.Vision
			m.Capabilities.VisionUnstated = false
		}
		if c.AudioInput != nil {
			m.Capabilities.AudioInput = *c.AudioInput
		}
		if c.AudioOutput != nil {
			m.Capabilities.AudioOutput = *c.AudioOutput
		}
		if c.PDFInput != nil {
			m.Capabilities.PDFInput = *c.PDFInput
		}
		if c.Streaming != nil {
			m.Capabilities.Streaming = *c.Streaming
		}
		if c.ResponseSchema != nil {
			m.Capabilities.ResponseSchema = *c.ResponseSchema
			m.Capabilities.ResponseSchemaUnstated = false
		}
		if c.SystemMessages != nil {
			m.Capabilities.SystemMessages = *c.SystemMessages
		}
		if c.PromptCaching != nil {
			m.Capabilities.PromptCaching = *c.PromptCaching
		}
		if c.Reasoning != nil {
			m.Capabilities.Reasoning = *c.Reasoning
		}
	}
}

// withManaged lays the managed providers' models over bundled. A model both
// have keeps bundled's prices: a managed entry has no cache-write and no
// long-prompt price, and a managed call is priced from the catalog, not from
// here. Its limits and capabilities are the managed entry's, which a managed
// call is held and checked by.
func withManaged(bundled, managed map[string]*ModelInfo) map[string]*ModelInfo {
	out := WithExtra(bundled, managed)
	for id, m := range managed {
		if listed := bundled[id]; listed != nil && listed.Pricing.InputPerToken > 0 {
			own := *m
			own.Pricing = listed.Pricing
			out[id] = &own
		}
	}
	return out
}

// WithExtra returns the bundled models plus extra, extra winning on a shared
// ID. Neither input is modified.
func WithExtra(bundled, extra map[string]*ModelInfo) map[string]*ModelInfo {
	if len(extra) == 0 {
		return bundled
	}
	out := make(map[string]*ModelInfo, len(bundled)+len(extra))
	for id, m := range bundled {
		out[id] = m
	}
	for id, m := range extra {
		out[id] = m
	}
	return out
}
