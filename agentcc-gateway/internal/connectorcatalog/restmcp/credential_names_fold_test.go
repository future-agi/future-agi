package restmcp

import (
	"encoding/json"
	"strings"
	"testing"
)

// A member named like a credential is one name however it is spelled: its
// case (folded the Unicode way, so the long s and the Kelvin sign are s and
// k), its width (a fullwidth letter is the letter) and its separators (_ -
// . space and any other punctuation) do not make it another name.

// credentialSpellings are spellings of the generic credential names, each
// with the name it spells.
var credentialSpellings = []struct{ spelling, name string }{
	{"api_key", "api_key"},
	{"API-Key", "api_key"},
	{"apiKey", "api_key"},
	{"Api_Key", "api_key"},
	{"API_KEY", "api_key"},
	{"api key", "api_key"},
	{"api.key", "api_key"},
	{"api/key", "api_key"},
	{"access-token", "access_token"},
	{"accessToken", "access_token"},
	{"Access.Token", "access_token"},
	{"\uff21\uff30\uff29\uff3f\uff2b\uff25\uff39", "api_key"}, // fullwidth API_KEY
	{"\uff41\uff50\uff49\uff2b\uff45\uff59", "api_key"},       // fullwidth apiKey
	{"\uff41\uff43\uff43\uff45\uff53\uff53\uff34\uff4f\uff4b\uff45\uff4e", "access_token"}, // fullwidth accessToken
	{"acce\u017f\u017f_token", "access_token"},                                             // long s
	{"ACCE\u017f\u017f-TOKEN", "access_token"},                                             // long s, upper case
	{"pa\u017f\u017fword", "password"},                                                     // long s
	{"\u017fecret_key", "secret_key"},                                                      // long s
	{"api_\u212aey", "api_key"},                                                            // Kelvin sign
	{"client\u2010secret", "client_secret"},                                                // Unicode hyphen
	{"refresh\u00a0token", "refresh_token"},                                                // no-break space
}

// TestCredentialNameKeyFoldsCaseWidthAndSeparators: every spelling has the
// key of the name it spells.
func TestCredentialNameKeyFoldsCaseWidthAndSeparators(t *testing.T) {
	for _, c := range credentialSpellings {
		if got, want := credentialNameKey(c.spelling), credentialNameKey(c.name); got != want || want == "" {
			t.Errorf("credentialNameKey(%+q) = %q, want %q (the key of %s)", c.spelling, got, want, c.name)
		}
	}
}

// TestRuntimeGateRefusesCredentialSpellingsAtEveryDepth: a member under any
// of the spellings, in Shopify's open GraphQL variables, in an object nested
// in them and in an object in a list in them, is refused before anything is
// sent, and the refusal repeats neither the spelling nor the value.
func TestRuntimeGateRefusesCredentialSpellingsAtEveryDepth(t *testing.T) {
	const query = `"query":"query($n: Int!) { products(first: $n) { edges { node { id } } } }"`
	member := func(name string) string {
		return jsonString(name) + `:"` + synthCredValue + `"`
	}
	for _, c := range credentialSpellings {
		for _, shape := range []struct{ label, variables string }{
			{"top", `{"n":1,` + member(c.spelling) + `}`},
			{"nested", `{"n":1,"filter":{"inner":{` + member(c.spelling) + `}}}`},
			{"list", `{"n":1,"rows":[{"ok":1},{` + member(c.spelling) + `}]}`},
		} {
			t.Run(shape.label+"/"+c.spelling, func(t *testing.T) {
				args := `{"body":{` + query + `,"variables":` + shape.variables + `}}`
				r, reqs := gateCall(t, "shopify", shopQueryTl, args)
				assertGateRefused(t, r, reqs, shopQueryTl, kwReserved, "/body/variables", synthCredValue)
				if strings.Contains(r.Raw, c.spelling) || strings.Contains(r.Raw, jsonString(c.spelling)) {
					t.Errorf("the refusal repeats the name %+q: %s", c.spelling, r.Raw)
				}
			})
		}
	}
}

// TestRuntimeGateSendsNamesThatOnlyResembleACredential: names that share
// letters with a credential name but are not one still reach the vendor.
func TestRuntimeGateSendsNamesThatOnlyResembleACredential(t *testing.T) {
	const query = `"query":"query($n: Int!) { products(first: $n) { edges { node { id } } } }"`
	for _, name := range []string{"api", "key", "token", "apiKeys", "access", "passwordHint", "keyApi"} {
		t.Run(name, func(t *testing.T) {
			args := `{"body":{` + query + `,"variables":{"n":1,` + jsonString(name) + `:"v"}}}`
			r, reqs := gateCall(t, "shopify", shopQueryTl, args)
			res := decodeCall(t, r)
			if res.IsError || len(reqs) != 1 {
				t.Fatalf("isError=%v (%s), %d vendor requests; want the call sent once", res.IsError, res.text(), len(reqs))
			}
		})
	}
}

// jsonString is s as a JSON string.
func jsonString(s string) string {
	b, err := json.Marshal(s)
	if err != nil {
		panic(err)
	}
	return string(b)
}
