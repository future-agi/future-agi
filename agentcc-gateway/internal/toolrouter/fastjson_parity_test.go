package toolrouter

import (
	"bytes"
	"encoding/json"
	"reflect"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

func TestFastJSONBundleAndTruthParityWithStdlib(t *testing.T) {
	raw, err := gunzipPreallocated(embeddedCatalogGz)
	if err != nil {
		t.Fatalf("gunzipPreallocated: %v", err)
	}
	got, err := decodeBundleFast(raw)
	if err != nil {
		t.Fatalf("decodeBundleFast: %v", err)
	}
	var want Bundle
	if err := json.NewDecoder(bytes.NewReader(raw)).Decode(&want); err != nil {
		t.Fatalf("stdlib decode: %v", err)
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("decodeBundleFast mismatch vs encoding/json")
	}

	gotTruth := parseCatalogTruthFast(connectors.BundleJSON())
	var rawTruth struct {
		Apps []struct {
			ID string `json:"id"`
		} `json:"apps"`
		Providers []struct {
			App       string `json:"app"`
			ID        string `json:"id"`
			Kind      string `json:"kind"`
			Lifecycle struct {
				Status string `json:"status"`
			} `json:"lifecycle"`
			Quality struct {
				Tier string `json:"tier"`
			} `json:"quality"`
			Auth struct {
				Kind            string `json:"kind"`
				CredentialParts []struct {
					Kind string `json:"kind"`
				} `json:"credentialParts"`
			} `json:"auth"`
			Upstream struct {
				Spec struct {
					URL string `json:"url"`
				} `json:"spec"`
			} `json:"upstream"`
			Tools struct {
				Items []struct {
					Title       string `json:"title"`
					InputSchema struct {
						Origin string `json:"x-origin"`
					} `json:"inputSchema"`
				} `json:"items"`
			} `json:"tools"`
		} `json:"providers"`
	}
	if err := json.NewDecoder(bytes.NewReader(connectors.BundleJSON())).Decode(&rawTruth); err != nil {
		t.Fatalf("stdlib truth decode: %v", err)
	}
	wantTruth := make(map[string]catalogTruth, len(rawTruth.Apps))
	for _, a := range rawTruth.Apps {
		if a.ID != "" {
			wantTruth[a.ID] = catalogTruth{tier: "listed"}
		}
	}
	for _, p := range rawTruth.Providers {
		if p.App == "" {
			continue
		}
		truth, ok := wantTruth[p.App]
		if !ok {
			truth = catalogTruth{tier: "listed"}
		}
		tier := p.Quality.Tier
		if tier == "" {
			tier = "listed"
		}
		if tierRank(tier) > tierRank(truth.tier) {
			truth.tier = tier
		}
		provHasHostSelector := false
		for _, part := range p.Auth.CredentialParts {
			if part.Kind == "host_selector" {
				provHasHostSelector = true
				truth.hasHostSelector = true
			}
		}
		if p.Kind == "rest" && p.Lifecycle.Status != "sunset" {
			authServed := p.Auth.Kind == "api_key" || p.Auth.Kind == "oauth2" || p.Auth.Kind == "managed_vendor" || p.Auth.Kind == "none"
			originClean := true
			hasBadSpec := manifest.HasDisallowedHTMLDocsSpecURL(p.App, p.ID, p.Upstream.Spec.URL)
			hasDoubled := false
			for _, item := range p.Tools.Items {
				if item.InputSchema.Origin != "" && !provHasHostSelector && isDemoOrPlaceholderHost(item.InputSchema.Origin) {
					originClean = false
				}
				if item.Title != "" {
					if _, ok := manifest.FindDoubledWord(item.Title); ok {
						hasDoubled = true
					}
				}
			}
			specClean := tier == "verified" || tier == "optimized" || (!hasBadSpec && !hasDoubled)
			if authServed && originClean && specClean {
				truth.hasRestRuntime = true
			}
		}
		truth.verified = truth.tier == "verified" || truth.tier == "optimized"
		wantTruth[p.App] = truth
	}
	if !reflect.DeepEqual(gotTruth, wantTruth) {
		t.Fatalf("parseCatalogTruthFast mismatch vs encoding/json")
	}
}
