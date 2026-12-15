package catalogparts_test

import (
	"encoding/json"
	"reflect"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate/catalogparts"
)

// verifyTooler is what the probe reads to learn the tool that checks a key.
type verifyTooler interface {
	VerifyTool(app, provider string) string
}

// A REST provider that declares auth.verify.tool gives it to the probe; a
// provider that declares none, or that the catalog does not have, gives "".
func TestFromManifestReadsTheVerifyToolOfARestProvider(t *testing.T) {
	cat := catalogparts.FromManifest(mustLoad(t, "../../../../catalog/connectors"))
	v, ok := cat.(verifyTooler)
	if !ok {
		t.Fatalf("%T has no VerifyTool", cat)
	}
	if got := v.VerifyTool("mailgun", "futureagi-rest"); got != "list_domains" {
		t.Errorf("mailgun/futureagi-rest verify tool = %q, want list_domains", got)
	}
	for _, missing := range [][2]string{{"mailgun", "other"}, {"nothing", "futureagi-rest"}} {
		if got := v.VerifyTool(missing[0], missing[1]); got != "" {
			t.Errorf("VerifyTool(%s, %s) = %q, want none", missing[0], missing[1], got)
		}
	}
}

// A provider of another kind never gives one, whatever its record declares.
func TestFromManifestGivesNoVerifyToolToAHostedProvider(t *testing.T) {
	cat := catalogparts.FromManifest(mustLoad(t, "testdata"))
	v, ok := cat.(verifyTooler)
	if !ok {
		t.Fatalf("%T has no VerifyTool", cat)
	}
	if got := v.VerifyTool("close", "close-mcp"); got != "" {
		t.Errorf("close/close-mcp verify tool = %q, want none", got)
	}
}

// verifyArguer is what the probe reads to learn the fixed arguments a verify
// tool is called with.
type verifyArguer interface {
	VerifyArguments(app, provider string) json.RawMessage
}

// Shopify checks a key with its read-only query tool and the fixed query
// { shop { name } }; a verify tool that takes none gives no arguments.
func TestFromManifestReadsTheVerifyArgumentsOfARestProvider(t *testing.T) {
	cat := catalogparts.FromManifest(mustLoad(t, "../../../../catalog/connectors"))
	v, ok := cat.(verifyArguer)
	if !ok {
		t.Fatalf("%T has no VerifyArguments", cat)
	}
	var got map[string]any
	if err := json.Unmarshal(v.VerifyArguments("shopify", "futureagi-rest"), &got); err != nil {
		t.Fatalf("shopify/futureagi-rest verify arguments: %v", err)
	}
	want := map[string]any{"body": map[string]any{"query": "{ shop { name } }"}}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("shopify/futureagi-rest verify arguments = %v, want %v", got, want)
	}
	if got := cat.(verifyTooler).VerifyTool("shopify", "futureagi-rest"); got != "shopify_graphql_query" {
		t.Errorf("shopify/futureagi-rest verify tool = %q, want shopify_graphql_query", got)
	}
	for _, none := range [][2]string{{"mailgun", "futureagi-rest"}, {"nothing", "futureagi-rest"}} {
		if got := v.VerifyArguments(none[0], none[1]); got != nil {
			t.Errorf("VerifyArguments(%s, %s) = %s, want none", none[0], none[1], got)
		}
	}
}
