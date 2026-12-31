package accountpool

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
)

const (
	// maxUserModels bounds the models a person names for one account.
	maxUserModels = 128
	// maxDiscoveredModels bounds the models kept from a provider's own list.
	maxDiscoveredModels = 512
	// maxModelPages bounds the pages read of one provider's list.
	maxModelPages = 20
	// maxModelsResponseBytes bounds one page of a provider's model list. OpenRouter's is over 1 MB.
	maxModelsResponseBytes = 4 << 20

	// openRouterAuto routes a request to a model by itself. It is kept wherever
	// OpenRouter lists it, also in a list that is cut.
	openRouterAuto = "openrouter/auto"
)

// discoveryResult is what a provider lists for one account.
type discoveryResult struct {
	Models    []string // usable for chat, in the provider's order
	Filtered  int      // listed, but not usable for chat or without a valid ID
	Truncated bool     // the provider lists more usable models than are kept
	Static    bool     // the provider has no list to ask for; Models are suggestions
}

type modelDiscoveryResult struct {
	at     time.Time
	result discoveryResult
}

// listedModel is one entry of a provider's model list, over all their formats.
type listedModel struct {
	ID           string    `json:"id"`
	Slug         string    `json:"slug"`       // Codex
	Name         string    `json:"name"`       // Gemini and Codex; a display name elsewhere
	Visibility   string    `json:"visibility"` // Codex
	Endpoints    *[]string `json:"endpoints"`  // OpenRouter
	Architecture struct {
		OutputModalities []string `json:"output_modalities"`
	} `json:"architecture"` // OpenRouter
	SupportedGenerationMethods *[]string `json:"supportedGenerationMethods"` // Gemini
}

type modelPage struct {
	Data          []listedModel `json:"data"`
	Models        []listedModel `json:"models"`
	HasMore       bool          `json:"has_more"`      // Anthropic
	LastID        string        `json:"last_id"`       // Anthropic
	NextPageToken string        `json:"nextPageToken"` // Gemini
}

// discoverModels reads the models that a's provider lists for it. An error is
// returned alone, never with a list that somebody could take for the provider's.
func (m *Manager) discoverModels(ctx context.Context, a *Account, creds CredentialMaterial) (discoveryResult, error) {
	if a == nil || creds.ActiveSecret() == "" {
		return discoveryResult{}, errors.New("missing account credentials")
	}
	if IsCodexOAuthAccount(a, creds) {
		return m.discoverCodexModels(ctx, a, creds)
	}
	if IsGitHubCopilotOAuthAccount(a, creds) {
		// GitHub OAuth tokens require Copilot token exchange rather than a direct /models call.
		return discoveryResult{Models: DefaultModelsForProvider("github-models"), Static: true}, nil
	}

	prov := strings.ToLower(strings.TrimSpace(a.Provider))
	base, headers := m.modelsBase(a, creds)
	if base == "" {
		return discoveryResult{}, fmt.Errorf("provider %s has no configured /models endpoint", prov)
	}
	if !isSafeOAuthURL(base) {
		return discoveryResult{}, errors.New("provider /models endpoint rejected by SSRF guard")
	}
	canon := canonicalCatalogProvider(prov)
	if canon == "anthropic" {
		headers = map[string]string{"anthropic-version": "2023-06-01"}
		if IsOAuthAuthType(a.AuthType) {
			headers["anthropic-beta"] = AnthropicOAuthBetaHeader
		}
	}

	var listed []listedModel
	query := url.Values{}
	switch canon {
	case "anthropic":
		query.Set("limit", "1000")
	case "google":
		query.Set("pageSize", "1000")
	}
	more := false
	for page := 0; page == 0 || more && page < maxModelPages; page++ {
		endpoint := base + "/models"
		if len(query) > 0 {
			endpoint += "?" + query.Encode()
		}
		got, err := m.readModelPage(ctx, a, creds, endpoint, "upstream /models", headers)
		if err != nil {
			return discoveryResult{}, err
		}
		entries := append(got.Data, got.Models...)
		listed = append(listed, entries...)

		param, next := "", ""
		switch canon {
		case "anthropic":
			param = "after_id"
			if got.HasMore {
				if next = got.LastID; next == "" && len(entries) > 0 {
					next = entries[len(entries)-1].ID
				}
			}
		case "google":
			param, next = "pageToken", got.NextPageToken
		}
		// A provider that names the same page again would be read forever.
		more = next != "" && next != query.Get(param)
		if more {
			query.Set(param, next)
		}
	}
	res := keepUsable(listed, usableFor(canon, prov))
	res.Truncated = res.Truncated || more
	if len(res.Models) == 0 {
		return discoveryResult{}, errors.New("upstream /models returned no valid model IDs")
	}
	return res, nil
}

// discoverCodexModels reads the models of a ChatGPT sign-in from its backend.
// A successful read is kept briefly so refresh storms do not hammer upstream.
func (m *Manager) discoverCodexModels(ctx context.Context, a *Account, creds CredentialMaterial) (discoveryResult, error) {
	m.modelDiscoveryMu.Lock()
	cached, ok := m.modelDiscoveryCache[a.ID]
	m.modelDiscoveryMu.Unlock()
	if ok && m.now().Sub(cached.at) < 5*time.Minute {
		res := cached.result
		res.Models = slices.Clone(res.Models)
		return res, nil
	}
	base := codexBackendBase
	m.mu.RLock()
	if ov := strings.TrimRight(strings.TrimSpace(m.providerBaseOverrides["openai-codex"]), "/"); ov != "" {
		base = ov
	}
	m.mu.RUnlock()
	page, err := m.readModelPage(ctx, a, creds, codexModelsURL(base), "codex models", codexAccountHeaders(a, creds))
	if err != nil {
		return discoveryResult{}, err
	}
	res := keepUsable(append(page.Data, page.Models...), func(l listedModel, _ string) bool {
		// Internal models (codex-auto-review) are listed as "hide". What
		// supported_in_api says is for API keys: a ChatGPT sign-in has those models.
		visibility := strings.ToLower(strings.TrimSpace(l.Visibility))
		return visibility == "" || visibility == "list"
	})
	if len(res.Models) == 0 {
		return discoveryResult{}, errors.New("codex models returned no valid model IDs")
	}
	kept := res
	kept.Models = slices.Clone(res.Models)
	m.modelDiscoveryMu.Lock()
	m.modelDiscoveryCache[a.ID] = modelDiscoveryResult{at: m.now(), result: kept}
	m.modelDiscoveryMu.Unlock()
	return res, nil
}

// forgetDiscoveredModels makes the next read of account id ask its provider.
func (m *Manager) forgetDiscoveredModels(id string) {
	m.modelDiscoveryMu.Lock()
	delete(m.modelDiscoveryCache, id)
	m.modelDiscoveryMu.Unlock()
}

// modelsBase is the base URL of a's model list and the headers that its
// provider asks for.
func (m *Manager) modelsBase(a *Account, creds CredentialMaterial) (string, map[string]string) {
	prov := strings.ToLower(strings.TrimSpace(a.Provider))
	m.mu.RLock()
	override := strings.TrimRight(strings.TrimSpace(m.providerBaseOverrides[prov]), "/")
	m.mu.RUnlock()
	if override != "" {
		return override, nil
	}
	base := ""
	var headers map[string]string
	if IsOAuthAuthType(a.AuthType) {
		cfg := ResolveOAuthInferenceConfig(a, creds)
		base, headers = strings.TrimRight(strings.TrimSpace(cfg.BaseURL), "/"), cfg.Headers
		if base != "" {
			switch cfg.APIFormat {
			case "anthropic":
				if !strings.HasSuffix(base, "/v1") {
					base += "/v1"
				}
			case "gemini":
				if !strings.HasSuffix(base, "/v1beta") && !strings.HasSuffix(base, "/v1") {
					base += "/v1beta"
				}
			}
		}
	}
	if base == "" {
		for _, p := range OfficialProviderCatalog() {
			if p.ID == prov {
				base = strings.TrimRight(p.DefaultBase, "/")
				break
			}
		}
	}
	return base, headers
}

// readModelPage reads one page of a's model list. call names it in an error,
// which never holds a host, an address or the provider's own message.
func (m *Manager) readModelPage(ctx context.Context, a *Account, creds CredentialMaterial, endpoint, call string, headers map[string]string) (modelPage, error) {
	var page modelPage
	m.mu.RLock()
	client := m.refreshClient
	m.mu.RUnlock()
	if client == nil {
		return page, errors.New("model refresh HTTP client unavailable")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return page, errors.New("failed to construct /models request")
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Authorization", "Bearer "+creds.ActiveSecret())
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := client.Do(req)
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) || errors.Is(ctx.Err(), context.DeadlineExceeded) {
			return page, fmt.Errorf("%s request timed out", call)
		}
		return page, fmt.Errorf("%s request failed", call)
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return page, fmt.Errorf("%s returned %w", call, refusalOf(a, "models", resp))
	}
	body, err := answer.Read(ctx, resp, maxModelsResponseBytes)
	if err != nil {
		return page, fmt.Errorf("failed to read %s response", call)
	}
	if err := answer.Unmarshal(ctx, body, &page); err != nil {
		return modelPage{}, fmt.Errorf("%s returned invalid JSON", call)
	}
	return page, nil
}

// keepUsable is the listed models that usable accepts, once each, cut to
// maxDiscoveredModels after all the others are left out.
func keepUsable(listed []listedModel, usable func(l listedModel, id string) bool) discoveryResult {
	var res discoveryResult
	seen := make(map[string]bool, len(listed))
	for _, l := range listed {
		id := strings.TrimSpace(l.ID)
		if id == "" {
			id = strings.TrimSpace(l.Slug)
		}
		if id == "" {
			id = strings.TrimPrefix(strings.TrimSpace(l.Name), "models/")
		}
		if seen[id] {
			continue
		}
		seen[id] = true
		if !isValidModelID(id) || !usable(l, id) {
			res.Filtered++
			continue
		}
		res.Models = append(res.Models, id)
	}
	if len(res.Models) > maxDiscoveredModels {
		res.Truncated = true
		if i := slices.Index(res.Models, openRouterAuto); i >= maxDiscoveredModels {
			res.Models[maxDiscoveredModels-1] = openRouterAuto
		}
		res.Models = res.Models[:maxDiscoveredModels:maxDiscoveredModels]
	}
	return res
}

// usableFor says which models of a provider's list can serve a chat request.
func usableFor(canon, prov string) func(l listedModel, id string) bool {
	switch canon {
	case "anthropic":
		return func(listedModel, string) bool { return true }
	case "openrouter":
		return usableOpenRouterModel
	}
	return func(l listedModel, id string) bool {
		if methods := l.SupportedGenerationMethods; methods != nil && !slices.Contains(*methods, "generateContent") {
			return false
		}
		// A Gemini model that draws answers generateContent, the call behind a
		// chat, with text too. Imagen, which only draws, does not list it.
		draws := canon == "google" && l.SupportedGenerationMethods != nil
		return !servesNoChat(prov, id, draws)
	}
}

// usableOpenRouterModel keeps the models that answer a chat with text, also
// when they can add a picture, audio or video. It leaves out the ones served
// only in batches, and those that give no text.
func usableOpenRouterModel(l listedModel, id string) bool {
	if strings.HasSuffix(id, ":batch") {
		return false
	}
	if l.Endpoints != nil && !slices.Contains(*l.Endpoints, "/api/v1/chat/completions") {
		return false
	}
	out := l.Architecture.OutputModalities
	return len(out) == 0 || slices.Contains(out, "text")
}

// servesNoChat reports whether the model table knows id as a model of another
// kind, such as embeddings or speech. An unknown model is not one. With
// imagesInChat a model that makes images is not one either.
func servesNoChat(prov, id string, imagesInChat bool) bool {
	for _, key := range []string{prov + "/" + id, id} {
		if info := modeldb.BundledModels[key]; info != nil && info.Mode != "" {
			return info.Mode != modeldb.ModeChat && !(imagesInChat && info.Mode == modeldb.ModeImageGeneration)
		}
	}
	return false
}

// sameModels reports whether a and b hold the same models, in any order.
func sameModels(a, b []string) bool {
	added, removed := modelChanges(a, b)
	return len(added) == 0 && len(removed) == 0
}

// modelChanges is what after has and before has not, and the reverse.
func modelChanges(before, after []string) (added, removed []string) {
	missing := func(from, in []string) []string {
		have := make(map[string]bool, len(in))
		for _, id := range in {
			have[id] = true
		}
		out := []string{}
		for _, id := range from {
			if !have[id] {
				out = append(out, id)
			}
		}
		return out
	}
	return missing(after, before), missing(before, after)
}

// oldDefaultModels is the list that accounts of a's provider got before their
// own list was read. It was once saved as if a person had chosen it.
func oldDefaultModels(a *Account) []string {
	switch {
	case IsCodexOAuthAccount(a, CredentialMaterial{}):
		return codexFallbackModels()
	case canonicalCatalogProvider(a.Provider) == "anthropic":
		return []string{"claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5", "claude-sonnet-4-5"}
	}
	return DefaultModelsForProvider(a.Provider)
}

// dropSavedDefaults undoes, once per account, a list of "chosen" models that
// is exactly the provider's old default list: no person chose it. A list with
// any other model in it, or with fewer, is a person's choice and stays whole.
func dropSavedDefaults(a *Account) {
	if a.UserModelsChecked {
		return
	}
	a.UserModelsChecked = true
	defaults := oldDefaultModels(a)
	if !a.ExplicitModels || len(defaults) == 0 {
		return
	}
	chosen := a.UserModels
	if len(chosen) == 0 {
		chosen = a.Models
	}
	if sameModels(defaults, sanitizeModels(chosen)) {
		a.UserModels, a.ExplicitModels = nil, false
	}
}
