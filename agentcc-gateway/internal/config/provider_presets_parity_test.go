package config

import (
	"errors"
	"io/fs"
	"net/url"
	"os"
	"regexp"
	"strings"
	"testing"
)

// The console's Add provider dialog states an address for each host it offers
// (REGISTRY_HOSTS). A host has the same one here, so a provider set up in
// config.yaml and one added on the page call the same URL.
//
// Go's test cache does not see changes to a file outside the module: after one to
// the page's file, run this with -count=1.
const pagePresetsFile = "../../../frontend/src/sections/gateway/providers/byok-presets.js"

// pageOnlyHosts have no preset here: DeepSeek has a default endpoint instead
// (providers.defaultProviderEndpoint).
var pageOnlyHosts = map[string]bool{"deepseek": true}

// pagePresetNames maps a page ID to the gateway's own name where they differ.
var pagePresetNames = map[string]string{"vercel-ai-gateway": "vercel"}

func pageHosts(t *testing.T) map[string]ProviderPreset {
	t.Helper()
	raw, err := os.ReadFile(pagePresetsFile)
	if errors.Is(err, fs.ErrNotExist) {
		t.Skip("the console is not in this checkout")
	}
	if err != nil {
		t.Fatal(err)
	}
	_, rest, found := strings.Cut(string(raw), "export const REGISTRY_HOSTS = Object.freeze([")
	list, _, closed := strings.Cut(rest, "\n]);")
	if !found || !closed {
		t.Fatal("REGISTRY_HOSTS is gone from byok-presets.js: this test must learn the new layout")
	}
	host := regexp.MustCompile(`(?s)\bid: "([^"]+)",\s+displayName: .*?\bapiFormat: "([^"]*)",.*?\bbaseUrl: "([^"]*)",\s+apiPathPrefix: "([^"]*)",`)
	hosts := map[string]ProviderPreset{}
	for _, m := range host.FindAllStringSubmatch(list, -1) {
		hosts[m[1]] = ProviderPreset{APIFormat: m[2], BaseURL: m[3], PathPrefix: m[4]}
	}
	if want := strings.Count(list, "displayName:"); len(hosts) != want || want == 0 {
		t.Fatalf("read %d of the page's %d hosts", len(hosts), want)
	}
	return hosts
}

func TestProviderPresetsMatchTheConsolesHosts(t *testing.T) {
	for id, page := range pageHosts(t) {
		name := id
		if own, ok := pagePresetNames[id]; ok {
			name = own
		}
		preset, ok := KnownProviders[name]
		if ok == pageOnlyHosts[id] {
			t.Errorf("%s: has a preset = %v, want %v", id, ok, !pageOnlyHosts[id])
			continue
		}
		if ok && preset != page {
			t.Errorf("%s: the gateway has %+v, the console %+v", id, preset, page)
		}
	}
}

func TestProviderPresetsAreWellFormed(t *testing.T) {
	for name, preset := range KnownProviders {
		if name != strings.ToLower(strings.TrimSpace(name)) || preset.APIFormat == "" {
			t.Errorf("%q: %+v", name, preset)
		}
		if preset.BaseURL == "" {
			if name != "azure" && name != "sglang_dedicated" {
				t.Errorf("%s has no address", name)
			}
		} else {
			u, err := url.Parse(preset.BaseURL)
			if err != nil || u.Scheme != "https" || u.Host == "" || u.RawQuery != "" || strings.HasSuffix(preset.BaseURL, "/") {
				t.Errorf("%s: address %q", name, preset.BaseURL)
			}
		}
		if preset.PathPrefix != normalizePathPrefix(preset.PathPrefix) {
			t.Errorf("%s: path prefix %q is not in its normal form", name, preset.PathPrefix)
		}
		if preset.APIFormat != "openai" {
			continue
		}
		// Only Perplexity serves chat completions without a version segment. For
		// any other host "" is a forgotten field.
		if (preset.PathPrefix == "") != (name == "perplexity") {
			t.Errorf("%s: path prefix %q", name, preset.PathPrefix)
		}
		if preset.PathPrefix != "" && strings.HasSuffix(preset.BaseURL, preset.PathPrefix) {
			t.Errorf("%s: %q already has the path prefix %q", name, preset.BaseURL, preset.PathPrefix)
		}
	}
}

func TestProviderPresetChatURLs(t *testing.T) {
	for name, want := range map[string]string{
		"deepinfra":  "https://api.deepinfra.com/v1/openai/chat/completions",
		"groq":       "https://api.groq.com/openai/v1/chat/completions",
		"perplexity": "https://api.perplexity.ai/chat/completions",
		"telnyx":     "https://api.telnyx.com/v2/ai/openai/chat/completions",
		"together":   "https://api.together.ai/v1/chat/completions",
		"vercel":     "https://ai-gateway.vercel.sh/v1/chat/completions",
	} {
		cfg := ProviderConfig{Type: name}
		ApplyProviderPreset(&cfg)
		if got := cfg.EndpointURL("/v1/chat/completions"); got != want {
			t.Errorf("%s: chat goes to %q, want %q", name, got, want)
		}
	}
}

// Perplexity's own address has no version segment for chat. A proxy in front of it
// that states no prefix still gets the usual one, as it did before.
func TestPerplexityPresetKeepsTheVersionForAnotherAddress(t *testing.T) {
	none := ""
	for _, tc := range []struct {
		name, baseURL string
		prefix        *string
		path, want    string
	}{
		{"own address, models", "", nil, "/v1/models", "https://api.perplexity.ai/v1/models"},
		{"own address, stated", "https://api.perplexity.ai/", nil, "/v1/chat/completions", "https://api.perplexity.ai/chat/completions"},
		{"proxy", "https://proxy.example/pplx", nil, "/v1/chat/completions", "https://proxy.example/pplx/v1/chat/completions"},
		{"proxy, no prefix stated by hand", "https://proxy.example/pplx", &none, "/v1/chat/completions", "https://proxy.example/pplx/chat/completions"},
	} {
		cfg := ProviderConfig{Type: "perplexity", BaseURL: tc.baseURL, APIPathPrefix: tc.prefix}
		ApplyProviderPreset(&cfg)
		again := cfg
		ApplyProviderPreset(&again)
		for _, c := range []ProviderConfig{cfg, again} {
			if got := c.EndpointURL(tc.path); got != tc.want {
				t.Errorf("%s: %q, want %q", tc.name, got, tc.want)
			}
		}
	}
}
