package toolpolicy

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/toolview"
)

// Plugin implements tool/function filtering as a pipeline plugin.
// Priority 36: after guardrails (34), before cache (37) and validation (70).
type Plugin struct {
	enabled            bool
	maxToolsPerRequest int
	defaultAction      string // "strip" or "reject"
	allow              policyNames
	deny               policyNames
	tenantStore        *tenant.Store
	native             sync.Map // request-local private prepared body/policy; finalizer removes it
}

// New creates a new tool policy plugin from config.
func New(cfg config.ToolPolicyConfig, tenantStore *tenant.Store) *Plugin {
	p := &Plugin{
		enabled:            cfg.Enabled,
		maxToolsPerRequest: cfg.MaxToolsPerRequest,
		defaultAction:      cfg.DefaultAction,
		allow:              newPolicyNames(cfg.Allow),
		deny:               newPolicyNames(cfg.Deny),
		tenantStore:        tenantStore,
	}
	if p.defaultAction == "" {
		p.defaultAction = "strip"
	}
	return p
}

// policyNames is one allow or deny list, held as two sets because a name means
// a different thing depending on what it is matched against.
//
// exact holds the names as the operator wrote them, and an application
// function is matched by that alone — two spellings of a function name are two
// different functions, and an application may legitimately call one of its own
// "codeExecution".
//
// builtin holds the canonical form of entries with known capability aliases —
// two spellings of google_search are one capability, so a list naming either
// covers it. Native built-ins without aliases use their exact protocol/version
// identity from exact instead.
//
// Merging the two is what let a rule about the built-in code_execution reach a
// custom function of the same name, in both directions.
type policyNames struct {
	exact   map[string]bool
	builtin map[string]bool
}

func newPolicyNames(names []string) policyNames {
	p := policyNames{
		exact:   make(map[string]bool, len(names)),
		builtin: make(map[string]bool, len(names)),
	}
	for _, name := range names {
		p.add(name)
	}
	return p
}

func (p policyNames) add(name string) {
	p.exact[name] = true
	if models.IsBuiltinCapability(name) {
		p.builtin[models.CanonicalCapability(name)] = true
	}
}

// has reports whether this list covers the tool.
func (p policyNames) has(tool toolRef) bool {
	if tool.group != "" && p.exact[tool.group] {
		return true
	}
	if tool.builtin {
		// Native protocol/version schemas also yield exact built-in identities
		// outside the shared capability alias table. Match those as written;
		// keep alias equivalence restricted to built-ins, not custom functions.
		return p.builtin[tool.name] || p.exact[tool.name]
	}
	return p.exact[tool.name]
}

// empty reports a list that was never configured, which an allowlist check
// reads as "no allowlist" rather than "allow nothing".
func (p policyNames) empty() bool { return len(p.exact) == 0 }

// toolRef is one tool to decide about, and whether alias equivalence applies.
type toolRef struct {
	name    string
	builtin bool
	group   string // the type of a custom or an MCP tool, which a list can name too
}

func (p *Plugin) Name() string  { return "toolpolicy" }
func (p *Plugin) Priority() int { return 36 } // After guardrails (34), before cache (37) and validation (70).

// ProcessRequest filters tools based on policy (global → org → per-key).
func (p *Plugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	// Embeddings, images, audio, ocr, rerank and search run the pipeline with
	// rc.Request nil; none can carry tools, and dereferencing here 500'd them.
	_, preparedNative := p.native.Load(rc)
	if rc.Request == nil || preparedNative {
		if err := p.PrepareNative(ctx, rc); err != nil {
			return pipeline.ResultError(err)
		}
		return pipeline.ResultContinue()
	}
	hasToolsVariant := hasCaseInsensitiveExtraKey(rc.Request.Extra, "tools")
	hasLegacyFunctions := hasCaseInsensitiveExtraKey(rc.Request.Extra, "functions")
	hasLegacyFunctionCall := hasCaseInsensitiveExtraKey(rc.Request.Extra, "function_call")
	hasWebSearchOptions := hasRawJSONField(rc.Request.Extra, "web_search_options")
	hasSearchParameters := hasRawJSONField(rc.Request.Extra, "search_parameters")
	if len(rc.Request.Tools) == 0 && !hasToolsVariant && !hasLegacyFunctions && !hasLegacyFunctionCall && !hasWebSearchOptions && !hasSearchParameters {
		return pipeline.ResultContinue()
	}

	effective := p.effective(rc)
	if !effective.enabled {
		return pipeline.ResultContinue()
	}

	if hasToolsVariant {
		if err := foldToolsVariantKeys(rc.Request); err != nil {
			return pipeline.ResultError(err)
		}
	}
	if hasLegacyFunctions {
		if err := normalizeExtraCaseKey(rc.Request.Extra, "functions", "invalid_functions"); err != nil {
			return pipeline.ResultError(err)
		}
	}
	if hasLegacyFunctionCall {
		if err := normalizeExtraCaseKey(rc.Request.Extra, "function_call", "invalid_function_call"); err != nil {
			return pipeline.ResultError(err)
		}
	}
	hasLegacyFunctions = hasRawJSONField(rc.Request.Extra, "functions")
	hasLegacyFunctionCall = hasRawJSONField(rc.Request.Extra, "function_call")

	var legacyFunctions []legacyFunctionEntry
	if hasLegacyFunctions {
		var err *models.APIError
		legacyFunctions, err = parseLegacyFunctions(rc.Request.Extra["functions"])
		if err != nil {
			return pipeline.ResultError(err)
		}
	}

	var legacyFunctionCall *legacyFunctionCallTarget
	if hasLegacyFunctionCall {
		var err *models.APIError
		legacyFunctionCall, err = parseLegacyFunctionCall(rc.Request.Extra["function_call"])
		if err != nil {
			return pipeline.ResultError(err)
		}
	}

	searchFieldCount := 0
	if hasWebSearchOptions {
		searchFieldCount++
	}
	if hasSearchParameters {
		searchFieldCount++
	}
	toolCount := len(rc.Request.Tools) + len(legacyFunctions) + searchFieldCount
	rc.Metadata["tools_requested"] = strconv.Itoa(toolCount)

	// Effective action: org overrides global if set.
	effectiveAction := effective.action

	// Check max tools per request (most restrictive wins).
	effectiveMaxTools := effective.max
	if effectiveMaxTools > 0 && toolCount > effectiveMaxTools {
		return pipeline.ResultError(models.ErrBadRequest(
			"too_many_tools",
			fmt.Sprintf("too many tools: %d exceeds maximum of %d", toolCount, effectiveMaxTools),
		))
	}

	// Filter tools: global deny → org deny → per-key deny → global allow → org allow → per-key allow.
	filtered := make([]models.Tool, 0, len(rc.Request.Tools))
	removedNames := 0 // of tools on servers
	var reader models.ToolReader
nextTool:
	for _, tool := range rc.Request.Tools {
		if err := nativeContextError(ctx, rc); err != nil {
			return pipeline.ResultError(err)
		}
		readings, clear := reader.Read(tool)
		if !clear {
			return pipeline.ResultError(models.ErrBadRequest("contradictory_tool", fmt.Sprintf(
				"a tools entry has a member twice, or more than %d members, or all entries have more than %d; an entry may name only one tool", models.MaxToolMembers, models.MaxToolsMembers)))
		}
		kept := tool
		// Each way in which a provider can read the entry has to pass.
		for _, tool := range readings {
			// An entry that declares a non-function type and a function name asks
			// for two things at once. Enforcing either one would leave the other
			// unchecked, so it is refused rather than resolved.
			if tool.ContradictsItsType() {
				if tool.Function.Name == "" {
					return pipeline.ResultError(models.ErrBadRequest(
						"contradictory_tool", "a custom tool has one name in \"custom\" and another one beside it; it may have only one"))
				}
				return pipeline.ResultError(models.ErrBadRequest(
					"contradictory_tool",
					fmt.Sprintf("tool declares type %q and function %q; a tools entry may name only one capability",
						tool.Type, tool.Function.Name),
				))
			}

			// The capability the provider will actually forward, and whether alias
			// equivalence applies to it. Reading Function.Name here instead let a
			// policy approve one capability while the provider sent another.
			ref := toolRef{name: tool.Capability(), builtin: tool.NamesBuiltinCapability()}
			if tool.DeclaredName != "" {
				ref.name = tool.DeclaredName // the provider is sent a shorter form of it
			}
			entry, named, readable := toolview.ReadChatTool(ctx, tool.Tool)
			if readable {
				ref = toolRef{name: entry.Name, builtin: entry.Group == "mcp", group: entry.Group}
			}
			reason, denied := p.denyReason(ref, effective)
			if !denied && named {
				// A list of denied tools can name it, or a tool on the server, which the
				// provider calls on its own.
				if err := nativeContextError(ctx, rc); err != nil {
					return pipeline.ResultError(err)
				}
				if !readable && p.namedDenied(effective, "") {
					return pipeline.ResultError(models.ErrBadRequest("invalid_tools", fmt.Sprintf(
						"the name of the tool of type %q cannot be read, so the tool policy cannot be applied", tool.Type)))
				}
				raw, offers := entry.Without(ctx, func(name string) bool { return p.namedDenied(effective, name) })
				if offers > 0 && raw != nil && effectiveAction != "reject" {
					kept = tool.Tool
					kept.Raw = raw
					removedNames += offers
				} else if offers > 0 {
					reason, denied = "a tool of "+strconv.Quote(entry.Name)+" is not allowed by policy", true
				}
			}
			if denied {
				if effectiveAction == "reject" {
					return pipeline.ResultError(models.ErrForbidden(reason))
				}
				removedNames += entry.Names()
				continue nextTool // strip
			}
		}

		filtered = append(filtered, kept)
	}

	removedCount := len(rc.Request.Tools) - len(filtered)
	if removedCount > 0 {
		dropChoiceOfRemoved(rc.Request, filtered)
	}
	rc.Request.Tools = filtered

	if hasLegacyFunctions {
		keptFunctions := make([]json.RawMessage, 0, len(legacyFunctions))
		for _, fn := range legacyFunctions {
			ref := toolRef{name: fn.name, builtin: false}
			if reason, denied := p.denyReason(ref, effective); denied {
				if effectiveAction == "reject" {
					return pipeline.ResultError(models.ErrForbidden(reason))
				}
				continue // strip
			}
			keptFunctions = append(keptFunctions, fn.raw)
		}
		removedCount += len(legacyFunctions) - len(keptFunctions)
		if len(keptFunctions) == 0 {
			delete(rc.Request.Extra, "functions")
			if hasLegacyFunctionCall && legacyFunctionCall != nil && legacyFunctionCall.name == "" {
				delete(rc.Request.Extra, "function_call")
			}
		} else {
			encoded, err := json.Marshal(keptFunctions)
			if err != nil {
				return pipeline.ResultError(models.ErrInternal("failed to encode filtered functions"))
			}
			rc.Request.Extra["functions"] = encoded
		}
	}

	if hasLegacyFunctionCall && legacyFunctionCall != nil && legacyFunctionCall.name != "" {
		ref := toolRef{name: legacyFunctionCall.name, builtin: false}
		if reason, denied := p.denyReason(ref, effective); denied {
			if effectiveAction == "reject" {
				return pipeline.ResultError(models.ErrForbidden(reason))
			}
			delete(rc.Request.Extra, "function_call")
			if !hasLegacyFunctions {
				removedCount++
			}
		} else {
			rc.Request.Extra["function_call"] = legacyFunctionCall.raw
		}
	}

	if hasWebSearchOptions || hasSearchParameters {
		ref := toolRef{name: models.CanonicalCapability("web_search"), builtin: true}
		if reason, denied := p.denyReason(ref, effective); denied {
			if effectiveAction == "reject" {
				return pipeline.ResultError(models.ErrForbidden(reason))
			}
			if hasWebSearchOptions {
				delete(rc.Request.Extra, "web_search_options")
				removedCount++
			}
			if hasSearchParameters {
				delete(rc.Request.Extra, "search_parameters")
				removedCount++
			}
		}
	}

	if removedCount > 0 {
		rc.Metadata["tools_filtered"] = strconv.Itoa(removedCount)
	}
	noteRemovedNames(rc, removedNames)

	return pipeline.ResultContinue()
}

// dropChoiceOfRemoved takes out of req what a provider refuses once only kept is left of
// its tools: any choice when no tool is left, and one that names a function that went. A
// list of allowed tools stays: without it the model could call the others.
func dropChoiceOfRemoved(req *models.ChatCompletionRequest, kept []models.Tool) {
	if len(kept) == 0 {
		req.ToolChoice, req.ParallelToolCalls = nil, nil
		return
	}
	name, ok := models.NamedToolChoice(req.ToolChoice)
	named := func(tool models.Tool) bool { return tool.IsFunction() && tool.Function.Name == name }
	if ok && slices.ContainsFunc(req.Tools, named) && !slices.ContainsFunc(kept, named) {
		req.ToolChoice = nil
	}
}

// noteRemovedNames records how many names of tools on servers the policy took out of the
// request, with those of an entry that went as a whole.
func noteRemovedNames(rc *models.RequestContext, n int) {
	if n > 0 {
		rc.Metadata["tool_names_filtered"] = strconv.Itoa(n)
	}
}

func (p *Plugin) denyReason(ref toolRef, effective effectivePolicy) (string, bool) {
	name := ref.name
	if p.enabled && p.deny.has(ref) {
		return fmt.Sprintf("tool %q is not allowed by policy", name), true
	}
	if effective.orgDeny.has(ref) {
		return fmt.Sprintf("tool %q is not allowed by org policy", name), true
	}
	if effective.keyDeny.has(ref) {
		return fmt.Sprintf("tool %q is not allowed for this API key", name), true
	}
	if p.enabled && !p.allow.empty() && !p.allow.has(ref) {
		return fmt.Sprintf("tool %q is not in the allowed list", name), true
	}
	if !effective.orgAllow.empty() && !effective.orgAllow.has(ref) {
		return fmt.Sprintf("tool %q is not in the org allowed list", name), true
	}
	if !effective.keyAllow.empty() && !effective.keyAllow.has(ref) {
		return fmt.Sprintf("tool %q is not allowed for this API key", name), true
	}
	return "", false
}

type legacyFunctionEntry struct {
	name string
	raw  json.RawMessage
}

type legacyFunctionCallTarget struct {
	name string
	raw  json.RawMessage // set with name
}

func hasRawJSONField(extra map[string]json.RawMessage, key string) bool {
	if extra == nil {
		return false
	}
	raw, ok := extra[key]
	if !ok {
		return false
	}
	trimmed := bytes.TrimSpace(raw)
	return len(trimmed) > 0 && !bytes.Equal(trimmed, []byte("null"))
}

func hasCaseInsensitiveExtraKey(extra map[string]json.RawMessage, canonical string) bool {
	for k, raw := range extra {
		if !strings.EqualFold(k, canonical) {
			continue
		}
		trimmed := bytes.TrimSpace(raw)
		if len(trimmed) > 0 && !bytes.Equal(trimmed, []byte("null")) {
			return true
		}
	}
	return false
}

// foldToolsVariantKeys folds any non-canonical letter-case "tools" keys from
// req.Extra (such as "Tools" or "TOOLS") into req.Tools and removes the
// alternate keys so policy enforcement and stripping cover every spelling.
func foldToolsVariantKeys(req *models.ChatCompletionRequest) *models.APIError {
	var variantKeys []string
	for k := range req.Extra {
		if strings.EqualFold(k, "tools") {
			variantKeys = append(variantKeys, k)
		}
	}
	sort.Strings(variantKeys)
	for _, k := range variantKeys {
		raw := bytes.TrimSpace(req.Extra[k])
		delete(req.Extra, k)
		if len(raw) == 0 || bytes.Equal(raw, []byte("null")) {
			continue
		}
		var parsed []models.Tool
		if err := json.Unmarshal(raw, &parsed); err != nil {
			return models.ErrBadRequest("invalid_tools", fmt.Sprintf("%s must be an array of tool definitions", k))
		}
		req.Tools = append(req.Tools, parsed...)
	}
	return nil
}

// normalizeExtraCaseKey folds non-canonical letter-case spellings of canonical
// (such as "Functions" or "Function_Call") into extra[canonical] and deletes
// the variant keys. Duplicate non-null spellings are refused as ambiguous.
func normalizeExtraCaseKey(extra map[string]json.RawMessage, canonical, errCode string) *models.APIError {
	var variantKeys []string
	for k := range extra {
		if k != canonical && strings.EqualFold(k, canonical) {
			variantKeys = append(variantKeys, k)
		}
	}
	if len(variantKeys) == 0 {
		return nil
	}
	sort.Strings(variantKeys)
	hasCanonical := hasRawJSONField(extra, canonical)
	for _, k := range variantKeys {
		raw := bytes.TrimSpace(extra[k])
		delete(extra, k)
		if len(raw) == 0 || bytes.Equal(raw, []byte("null")) {
			continue
		}
		if hasCanonical {
			return models.ErrBadRequest(errCode, fmt.Sprintf("duplicate %s field under multiple letter cases", canonical))
		}
		extra[canonical] = raw
		hasCanonical = true
	}
	return nil
}

func parseLegacyFunctions(raw json.RawMessage) ([]legacyFunctionEntry, *models.APIError) {
	var items []json.RawMessage
	if err := json.Unmarshal(raw, &items); err != nil {
		return nil, models.ErrBadRequest("invalid_functions", "functions must be an array of function definitions")
	}
	entries := make([]legacyFunctionEntry, 0, len(items))
	for _, item := range items {
		name, checked, ok := legacyFunctionName(item)
		if !ok {
			return nil, models.ErrBadRequest("invalid_functions", "each entry in functions must be an object with a non-empty name")
		}
		entries = append(entries, legacyFunctionEntry{name: name, raw: checked})
	}
	return entries, nil
}

func parseLegacyFunctionCall(raw json.RawMessage) (*legacyFunctionCallTarget, *models.APIError) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return nil, nil
	}
	if trimmed[0] == '"' {
		var mode string
		if err := json.Unmarshal(trimmed, &mode); err != nil || (mode != "none" && mode != "auto") {
			return nil, models.ErrBadRequest("invalid_function_call", `function_call string must be "none" or "auto"`)
		}
		return &legacyFunctionCallTarget{}, nil
	}
	name, checked, ok := legacyFunctionName(trimmed)
	if !ok {
		return nil, models.ErrBadRequest("invalid_function_call", `function_call must be "none", "auto", or an object with a non-empty name`)
	}
	return &legacyFunctionCallTarget{name: name, raw: checked}, nil
}

// legacyFunctionName returns the function's name and the object to send; both
// come from the same parse.
func legacyFunctionName(raw json.RawMessage) (string, json.RawMessage, bool) {
	var obj map[string]json.RawMessage
	if json.Unmarshal(raw, &obj) != nil {
		return "", nil, false
	}
	var name string
	if json.Unmarshal(obj["name"], &name) != nil || strings.TrimSpace(name) == "" {
		return "", nil, false
	}
	// Send the decoded name, and no second name under another letter case.
	for key := range obj {
		if key != "name" && strings.EqualFold(key, "name") {
			delete(obj, key)
		}
	}
	obj["name"], _ = json.Marshal(name) // a string always encodes
	checked, err := json.Marshal(obj)
	return name, checked, err == nil
}

// ProcessResponse is a no-op.
func (p *Plugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// parseCSV splits a CSV string into a set, ignoring empty strings.
func parseCSV(s string) policyNames {
	if s == "" {
		return policyNames{}
	}
	parts := strings.Split(s, ",")
	m := newPolicyNames(nil)
	for _, p := range parts {
		if t := strings.TrimSpace(p); t != "" {
			m.add(t)
		}
	}
	return m
}
