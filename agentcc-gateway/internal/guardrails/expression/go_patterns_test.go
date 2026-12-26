package expression

import (
	"encoding/json"
	"os"
	"regexp"
	"slices"
	"strings"
	"testing"
	"unicode"
)

// testdata/go_patterns.json is read by the app's tests too: the app names a pattern that
// the gateway cannot compile, and must never name one that it can.
func TestPatternsCompileAsTheAppSays(t *testing.T) {
	raw, err := os.ReadFile("testdata/go_patterns.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases struct {
		Classes  []string `json:"classes"`
		Unread   []string `json:"refused_classes"`
		Compiles []string `json:"compiles"`
		Refused  []struct {
			Pattern string `json:"pattern"`
		} `json:"refused"`
	}
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases.Classes) == 0 || len(cases.Compiles) == 0 || len(cases.Refused) == 0 {
		t.Fatal("no cases")
	}
	for _, pattern := range cases.Compiles {
		if _, err := regexp.Compile(pattern); err != nil {
			t.Errorf("%s: %v, but the app takes it", pattern, err)
		}
	}
	for _, c := range cases.Refused {
		if _, err := regexp.Compile(c.Pattern); err == nil {
			t.Errorf("%s compiles, but the app says that it does not", c.Pattern)
		}
	}
	names := []string{"Any", "Assigned", "ASCII", "LC"}
	for name := range unicode.Categories {
		names = append(names, name)
	}
	for name := range unicode.Scripts {
		names = append(names, name)
	}
	for name := range unicode.CategoryAliases {
		names = append(names, name)
	}
	for _, name := range names {
		plain := strings.NewReplacer("_", "", "-", "", " ", "").Replace(name)
		plain = strings.ToUpper(plain[:1]) + strings.ToLower(plain[1:])
		if !slices.Contains(cases.Classes, plain) {
			t.Errorf("the app does not know \\p{%s}: add %s to classes and to its own list", name, plain)
		}
		for _, written := range []string{name, plain, strings.ToLower(name), strings.ReplaceAll(name, "_", " ")} {
			_, err := regexp.Compile(`\p{` + written + `}`)
			switch unread := slices.Contains(cases.Unread, plain); {
			case err == nil && unread:
				t.Errorf("\\p{%s} compiles now: take %s out of refused_classes and of the app's REFUSED_CLASSES", written, plain)
			case err != nil && !unread:
				t.Errorf("\\p{%s}: %v, but the app takes it: add %s to refused_classes and to the app's REFUSED_CLASSES", written, err, plain)
			}
		}
	}
}
