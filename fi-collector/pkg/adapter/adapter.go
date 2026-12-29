// Package adapter splits OpenTelemetry span attributes into the typed
// columns of the CH 25.3 spans table: attrs_string / attrs_number /
// attrs_bool typed Maps, plus an attributes_extra JSON overflow tier.
//
// This is the GO port of futureagi/tracer/services/clickhouse/v2/adapter.py:
// split_attributes() that powers the one-shot historical backfill — same rules,
// same overflow-key prefix list, same bool-vs-int discrimination. We keep both
// implementations in lockstep so backfilled rows and live-ingested rows look
// identical to downstream queries.
//
// The function is intentionally allocator-light: it writes into caller-
// provided maps and a strings.Builder for the JSON overflow. At 1B
// spans/day the GC overhead of per-call allocations would dominate.
package adapter

import (
	"encoding/json"
	"math"
	"strconv"
	"strings"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// Attribute keys whose values stay in the typed-JSON overflow regardless of
// their scalar type. These are LLM message arrays + content payloads — they
// often look like strings (so would otherwise land in attrs_string) but are
// usually nested objects whose shape varies per row, so leaving them in
// overflow keeps the typed Maps' cardinality bounded.
//
// Must match _OVERFLOW_KEY_PREFIXES in
// futureagi/tracer/services/clickhouse/v2/adapter.py.
var overflowKeyPrefixes = []string{
	"llm.prompt",
	"llm.completion",
	"llm.messages",
	"input.value",
	"output.value",
	"retrieval.documents",
	"embedding.embeddings",
	"raw_log",
}

// Scalar keys that match an overflow prefix but stay typed, checked first.
// Must match _TYPED_KEY_EXCEPTIONS in
// futureagi/tracer/services/clickhouse/v2/adapter.py.
var typedKeyExceptions = map[string]struct{}{
	"llm.prompt_template.version": {},
}

// Float64-safe integer range. Larger ints get demoted to overflow rather
// than silently losing precision.
const (
	maxSafeInt = 9007199254740992
	minSafeInt = -9007199254740992
)

// IsFileReadKey identifies the span-only, ordinal/count file evidence namespace:
// fi.skill.files_read and the keys below it, also when the key holds them
// after another prefix, as whole segments (x.fi.skill.files_read.path, or
// x.fi.skill.files_read at the end). A flat store reads such a key as a path
// into the namespace. x.fi.skill.files_reader and fi.x.skill.files_read are
// outside it. NUL characters are removed first: the Postgres copy drops them
// from jsonb keys, so a key split by them is stored inside the namespace.
func IsFileReadKey(key string) bool {
	key = strings.ReplaceAll(key, "\x00", "")
	return key == "fi.skill.files_read" ||
		strings.HasPrefix(key, "fi.skill.files_read.") ||
		strings.Contains(key, ".fi.skill.files_read.") ||
		strings.HasSuffix(key, ".fi.skill.files_read")
}

func validFileReadValue(key string, value pcommon.Value) bool {
	switch key {
	case "fi.skill.files_read.ordinal":
		if value.Type() != pcommon.ValueTypeSlice || value.Slice().Len() > 32 {
			return false
		}
		items := value.Slice()
		for i := 0; i < items.Len(); i++ {
			item := items.At(i)
			if item.Type() != pcommon.ValueTypeInt || item.Int() < 0 || item.Int() > 999999 {
				return false
			}
		}
		return true
	case "fi.skill.files_read.unmanaged_count", "fi.skill.files_read.dropped_count":
		return value.Type() == pcommon.ValueTypeInt && value.Int() >= 0 && value.Int() <= math.MaxInt32
	default:
		return false
	}
}

// Split routes each attribute into the right destination map. Overflow goes
// into a JSON object that the caller serialises to a string for the
// attributes_extra column.
//
// Caller owns the destination maps + the overflow buffer; this function
// only writes. Safe to reuse maps across spans by clearing them first.
func Split(
	attrs pcommon.Map,
	attrsString map[string]string,
	attrsNumber map[string]float64,
	attrsBool map[string]uint8,
	overflow map[string]any,
) {
	attrs.Range(func(k string, v pcommon.Value) bool {
		// This namespace is assigned by the collector, never by the sender.
		if strings.HasPrefix(strings.ReplaceAll(k, "\x00", ""), SkillReadPrefix) {
			return true
		}
		if IsFileReadKey(k) && !validFileReadValue(k, v) {
			return true
		}
		// A value that can hold the namespace nested inside it is checked as
		// the Python OTLP writers check it (file_read_holders.go). An
		// unchanged value is stored below as any other value is.
		if isFileReadHolder(k) {
			if value, keep, changed := checkFileReadHolder(k, v); changed {
				if !keep {
					return true
				}
				if text, ok := value.(string); ok && !hasOverflowPrefix(k) {
					attrsString[k] = text
				} else {
					overflow[k] = value
				}
				return true
			}
		} else if value, keep, changed := checkNestedFileRead(k, v); changed {
			// Any other value loses what it holds of the namespace: the keys
			// nested in a map or a list that name it or a container, and JSON
			// text that names it, which is read and cleaned, or dropped when
			// it only looks like JSON. A changed value, text included, is
			// stored in the overflow.
			if keep {
				overflow[k] = value
			}
			return true
		}
		if hasOverflowPrefix(k) {
			overflow[k] = otelValueToJSON(v)
			return true
		}

		switch v.Type() {
		case pcommon.ValueTypeStr:
			attrsString[k] = v.Str()
		case pcommon.ValueTypeBool:
			// MUST come before any int path. (In Go bool isn't an int subtype
			// like Python, but the rule still matters for the legibility of
			// the spec mirrored across both implementations.)
			if v.Bool() {
				attrsBool[k] = 1
			} else {
				attrsBool[k] = 0
			}
		case pcommon.ValueTypeInt:
			n := v.Int()
			if n >= minSafeInt && n <= maxSafeInt {
				attrsNumber[k] = float64(n)
			} else {
				overflow[k] = n
			}
		case pcommon.ValueTypeDouble:
			f := v.Double()
			// Finite iff neither NaN nor ±Inf (the std library has no
			// math.IsFinite).
			if isFinite(f) {
				attrsNumber[k] = f
			} else {
				// NaN / +Inf / -Inf survive into overflow as their JSON-encoded
				// representation rather than corrupting a Float64 Map.
				overflow[k] = otelValueToJSON(v)
			}
		case pcommon.ValueTypeMap, pcommon.ValueTypeSlice, pcommon.ValueTypeBytes:
			overflow[k] = otelValueToJSON(v)
		case pcommon.ValueTypeEmpty:
			overflow[k] = nil
		default:
			// Defensive: future OTel value types fall through to overflow.
			overflow[k] = v.AsString()
		}
		return true
	})
	deriveMetadataScalars(attrsString, attrsNumber, attrsBool, overflow)
}

// OverflowToJSON serialises the overflow map as JSON text suitable for the
// `attributes_extra String` column wire format. Returns "{}" for empty.
//
// NOTE: CH 25.x typed JSON auto-flattens dotted keys at write time, so
// `{"a.b": 1}` ends up stored as `{"a": {"b": 1}}` and is queried via
// `attributes_extra.a.b.:Int64`. The wire format we emit here is just
// JSON text — CH does the path flattening server-side.
func OverflowToJSON(overflow map[string]any) string {
	if len(overflow) == 0 {
		return "{}"
	}
	b, err := json.Marshal(overflow)
	if err != nil {
		// json.Marshal on a map[string]any only errors on unsupported types
		// (channels, functions). Our values come from OTel pdata so this is
		// effectively unreachable; return empty rather than dropping the row.
		return "{}"
	}
	return string(b)
}

// hasOverflowPrefix walks the prefix list with explicit early-exit. Hot path
// per attribute — keep it allocation-free.
func hasOverflowPrefix(key string) bool {
	if _, ok := typedKeyExceptions[key]; ok {
		return false
	}
	if key == "raw_log" || strings.HasPrefix(key, "raw_log.") {
		return true
	}
	for _, p := range overflowKeyPrefixes {
		if p == "raw_log" {
			continue
		}
		if strings.HasPrefix(key, p) {
			return true
		}
	}
	return false
}

// MapToJSON converts a pcommon.Map into a JSON-encodable map, stringifying
// non-finite floats so json.Marshal never fails.
func MapToJSON(attributes pcommon.Map) map[string]any {
	out := make(map[string]any, attributes.Len())
	attributes.Range(func(key string, value pcommon.Value) bool {
		out[key] = otelValueToJSON(value)
		return true
	})
	return out
}

// otelValueToJSON converts a pcommon.Value into a plain Go value suitable
// for json.Marshal. We don't use the OTel-native AsRaw() helper because at
// 1B spans/day its reflection-heavy implementation showed up in CPU
// profiles. This explicit switch is ~6× faster on a Slice-heavy workload.
func otelValueToJSON(v pcommon.Value) any {
	switch v.Type() {
	case pcommon.ValueTypeStr:
		return v.Str()
	case pcommon.ValueTypeInt:
		return v.Int()
	case pcommon.ValueTypeDouble:
		f := v.Double()
		if math.IsNaN(f) {
			return "NaN"
		}
		if math.IsInf(f, +1) {
			return "Inf"
		}
		if math.IsInf(f, -1) {
			return "-Inf"
		}
		return f
	case pcommon.ValueTypeBool:
		return v.Bool()
	case pcommon.ValueTypeEmpty:
		return nil
	case pcommon.ValueTypeBytes:
		return v.Bytes().AsRaw()
	case pcommon.ValueTypeSlice:
		s := v.Slice()
		out := make([]any, s.Len())
		for i := 0; i < s.Len(); i++ {
			out[i] = otelValueToJSON(s.At(i))
		}
		return out
	case pcommon.ValueTypeMap:
		m := v.Map()
		out := make(map[string]any, m.Len())
		m.Range(func(k string, v pcommon.Value) bool {
			out[k] = otelValueToJSON(v)
			return true
		})
		return out
	default:
		return v.AsString()
	}
}

// HotKeyDerivation centralises the "promote-to-first-class-column" mapping
// for OTel GenAI semantic-convention keys. The CH schema has these as
// MATERIALIZED columns (so reads don't touch the map); we still derive them
// in Go for the columns that aren't materialized (model, provider, etc.)
// or for cases where the materialized derivation is too lossy.
type HotKeys struct {
	Model            string
	Provider         string
	GenAISystem      string
	GenAIOperation   string
	OperationName    string
	PromptTokens     int32
	CompletionTokens int32
	TotalTokens      int32
	Cost             float64
	CostUserSet      bool
}

// DeriveHotKeys reads the typed-Map results from Split and pulls out the
// columns we promote to first-class. Returning a struct (vs writing into
// the caller's row) keeps the API testable without dragging in the full
// CHSpan struct.
func DeriveHotKeys(
	attrsString map[string]string,
	attrsNumber map[string]float64,
) HotKeys {
	hk := HotKeys{}
	hk.Model = firstString(attrsString, modelNameKeys)
	hk.Provider = firstString(attrsString, providerKeys)
	// gen_ai_system is its own CH column: keep the raw deprecated key verbatim.
	hk.GenAISystem = attrsString["gen_ai.system"]
	if v, ok := attrsString["gen_ai.operation.name"]; ok {
		hk.GenAIOperation = v
		hk.OperationName = v
	}
	if v, ok := firstNumber(attrsString, attrsNumber, inputTokenKeys); ok {
		hk.PromptTokens = int32(v)
	}
	if v, ok := firstNumber(attrsString, attrsNumber, outputTokenKeys); ok {
		hk.CompletionTokens = int32(v)
	}
	if v, ok := firstNumber(attrsString, attrsNumber, totalTokenKeys); ok {
		hk.TotalTokens = int32(v)
	} else if hk.PromptTokens+hk.CompletionTokens > 0 {
		// Derive total when only the parts are present (some SDKs don't emit total).
		hk.TotalTokens = hk.PromptTokens + hk.CompletionTokens
	}
	// User-provided cost — Django calculate_cost precedence (otel.py:1666):
	// cost.total wins; else input+output when either side present. An explicit
	// user 0 is respected (CostUserSet gates the token-pricing fallback later).
	//
	// Only when no Django cost key is present, a sender's billed cost
	// (gen_ai.usage.*_cost, e.g. OpenRouter Broadcast) is read with the same
	// rule: total, else input+output. It is user-provided too, so it also wins
	// over token pricing, and an explicit 0 (a free model) stays 0.
	//
	// Three precise deviations from Django here, all a consequence of
	// firstNumber returning ok=false on an unparseable string instead of
	// Django's int()/float() coercion (which raised and was caught to 0).
	// A string that parses to NaN/±Inf also counts as unparseable (see
	// firstNumber), so it takes the same paths, and so does an input + output
	// sum of finite sides that overflows to ±Inf (see userCost):
	//
	//  1. Unparseable cost string on BOTH sides, or on the only side present
	//     (e.g. cost.total alone is garbage): we fall through to token-based
	//     pricing below. Django: cost=0, and CostUserSet-equivalent stays
	//     true (still user-set, just zero) — i.e. Django never falls back to
	//     token pricing here, we do.
	//  2. One side unparseable, the other side parseable (e.g. cost.input is
	//     garbage but cost.output parses): we keep the parseable side's value
	//     as the user cost (in + out, with the bad side contributing 0).
	//     Django: the whole sum resolves to 0 (its int()/float() coercion
	//     wraps the combined expression, not each side independently).
	//  3. TotalTokens: when no total-tokens alias is present, we synthesize
	//     TotalTokens = PromptTokens + CompletionTokens (see below). Django
	//     never derived this — Django-backfilled rows have TotalTokens 0/NULL
	//     in cases where a live (fi-collector-written) row for the same
	//     shape has the derived sum.
	if v, ok := userCost(attrsString, attrsNumber, costTotalKeys, costInputKeys, costOutputKeys); ok {
		hk.Cost, hk.CostUserSet = v, true
	} else if v, ok := userCost(attrsString, attrsNumber, senderCostTotalKeys, senderCostInputKeys, senderCostOutputKeys); ok {
		hk.Cost, hk.CostUserSet = v, true
	}
	return hk
}

// ProviderIs reports whether any provider alias (providerKeys, which include
// gen_ai.system) names provider, ignoring case. Unlike HotKeys.Provider it
// looks past the first non-empty alias.
func ProviderIs(attrsString map[string]string, provider string) bool {
	for _, k := range providerKeys {
		if v := attrsString[k]; v != "" && strings.EqualFold(v, provider) {
			return true
		}
	}
	return false
}

// userCost applies the cost rule to one set of keys: the first usable total
// key wins; else input + output when either side is usable. Each side is
// finite and nonnegative (firstCost), but their sum can still overflow to +Inf
// (1e308 + 1e308): a non-finite sum counts as absent too, so the caller falls
// through to the next set of keys, then to token pricing.
func userCost(
	attrsString map[string]string,
	attrsNumber map[string]float64,
	totalKeys, inputKeys, outputKeys []string,
) (float64, bool) {
	if v, ok := firstCost(attrsString, attrsNumber, totalKeys); ok {
		return v, true
	}
	in, okIn := firstCost(attrsString, attrsNumber, inputKeys)
	out, okOut := firstCost(attrsString, attrsNumber, outputKeys)
	if okIn || okOut {
		if sum := in + out; isFinite(sum) {
			return sum, true
		}
	}
	return 0, false
}

// Attribute alias tables — mirror (priority order preserved; providerKeys
// documents its one deliberate reordering) of the Django AttributeRegistry
// (futureagi/tracer/utils/semantic_conventions.py, class AttributeAliases) that
// the retired OTLP converter used. PRIORITY ORDER IS LOAD-BEARING: it must match
// Django so live rows agree with backfilled rows. Do not reorder.
var (
	modelNameKeys = []string{
		"llm.model_name",        // FI / OpenInference
		"gen_ai.request.model",  // OTel GenAI (request)
		"gen_ai.response.model", // OTel GenAI (response — resolved model names)
		"llm.request.model",     // OpenLLMetry
	}
	// Django checked SpanAttributes.PROVIDER_NAME ("gen_ai.provider.name")
	// explicitly BEFORE the registry aliases (otel.py:1556), so it leads here.
	// "llm.provider" was never a Django alias but is kept last so rows written
	// by older fi-collector builds keep resolving the same way.
	providerKeys = []string{
		"gen_ai.provider.name", // OTel GenAI — current canonical
		"llm.system",           // FI
		"gen_ai.system",        // OTel GenAI — deprecated
		"llm.vendor",           // OpenLLMetry
		"llm.provider",         // legacy fi-collector
	}
	// The token lists end with keys Django's AttributeRegistry doesn't have.
	// They come last, so a span carrying a Django key resolves exactly as
	// before.
	inputTokenKeys = []string{
		"llm.token_count.prompt",    // FI / OpenInference
		"gen_ai.usage.input_tokens", // OTel GenAI
		"llm.usage.prompt_tokens",   // OpenLLMetry
		// Deprecated OTel GenAI name, renamed to gen_ai.usage.input_tokens.
		// OpenRouter Broadcast's webhook example and older OpenLLMetry still
		// send it; Django's otel_genai / openllmetry adapters read it.
		"gen_ai.usage.prompt_tokens",
	}
	outputTokenKeys = []string{
		"llm.token_count.completion",
		"gen_ai.usage.output_tokens",
		"llm.usage.completion_tokens",
		"gen_ai.usage.completion_tokens", // deprecated OTel GenAI name, as above
	}
	totalTokenKeys = []string{
		"llm.token_count.total",
		"gen_ai.usage.total_tokens",
		"llm.usage.total_tokens",
	}
	costTotalKeys  = []string{"gen_ai.cost.total", "llm.cost.total"}
	costInputKeys  = []string{"gen_ai.cost.input", "llm.cost.prompt"}
	costOutputKeys = []string{"gen_ai.cost.output", "llm.cost.completion"}
	// The cost the sender charged, in USD (OpenRouter Broadcast). Not a Django
	// alias; DeriveHotKeys reads these only when no key above is present.
	// OpenRouter's total includes its fees, so it can exceed input + output,
	// and the total-first rule keeps it.
	senderCostTotalKeys  = []string{"gen_ai.usage.total_cost"}
	senderCostInputKeys  = []string{"gen_ai.usage.input_cost"}
	senderCostOutputKeys = []string{"gen_ai.usage.output_cost"}
)

// firstString returns the value of the first alias present in attrsString.
func firstString(attrsString map[string]string, keys []string) string {
	for _, k := range keys {
		if v, ok := attrsString[k]; ok && v != "" {
			return v
		}
	}
	return ""
}

// firstNumber walks aliases in priority order. For each key it checks the
// typed-number map first, then falls back to parsing a string-typed value —
// Django's get_attribute read the raw attribute dict and int()/float()-coerced,
// so numeric-as-string payloads must not be dropped here.
//
// A string that parses to NaN or ±Inf ("nan", "Inf", "-infinity", any case)
// counts as absent, exactly like a typed non-finite double, which Split keeps
// out of attrsNumber: the next alias is used, or the caller sees no value
// (cost then falls through to token pricing; tokens stay 0). Django's float()
// accepted these strings; here they take the unparseable-string paths that
// DeriveHotKeys describes, since a non-finite cost or token count cannot be
// stored, summed or JSON-encoded.
func firstNumber(
	attrsString map[string]string,
	attrsNumber map[string]float64,
	keys []string,
) (float64, bool) {
	for _, k := range keys {
		if v, ok := attrsNumber[k]; ok {
			return v, true
		}
		if s, ok := attrsString[k]; ok {
			if v, err := strconv.ParseFloat(strings.TrimSpace(s), 64); err == nil && isFinite(v) {
				return v, true
			}
		}
	}
	return 0, false
}

// firstCost is firstNumber for a charge: a negative amount, like an
// unparseable one, counts as absent, so the next alias is used, or the caller
// falls through to the next set of keys, then to token pricing (as Django
// does). An explicit 0 is a charge. Token counts keep firstNumber.
func firstCost(
	attrsString map[string]string,
	attrsNumber map[string]float64,
	keys []string,
) (float64, bool) {
	for _, k := range keys {
		if v, ok := firstNumber(attrsString, attrsNumber, []string{k}); ok && v >= 0 {
			return v, true
		}
	}
	return 0, false
}

// isFinite reports whether f is neither NaN nor ±Inf.
func isFinite(f float64) bool {
	return !math.IsNaN(f) && !math.IsInf(f, 0)
}
