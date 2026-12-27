package models_test

import (
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

// A Usage that is written as a plain literal has token counts that nobody reported:
// they are replaced by an estimate. So a count that a provider reported goes through
// NewUsage, and these are the only files that write one by hand.
var plainUsages = map[string]string{
	"server/responses_stream_usage.go": "an estimate, and marked as one",
	"plugins/cost/admission_price.go":  "a price asked for before the call",
	"plugins/cost/finalize.go":         "the counts recorded on an earlier attempt, priced as they are",
	"plugins/cost/price_attempt.go":    "details only, to parse them",
}

// These files set such a count on a record of their own, which is no Usage.
var ownCounts = map[string]string{
	"accountpool/quota.go":      "what a subscription account used",
	"server/hook_attempts.go":   "the attempt of a call",
	"plugins/cost/finalize.go":  "the attempt of a call",
	"plugins/logging/record.go": "the request log",
}

func TestReportedCountsAreNoPlainUsage(t *testing.T) {
	literal := regexp.MustCompile(`(?m)[^*]\bmodels\.Usage\{(\w|$)`)
	assigned := regexp.MustCompile(`\.(Prompt|Completion)Tokens(, [\w.]+)* *[-+]?=[^=]`)
	err := filepath.WalkDir("..", func(path string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
			return err
		}
		source, err := os.ReadFile(path)
		if name := strings.TrimPrefix(filepath.ToSlash(path), "../"); literal.Match(source) && plainUsages[name] == "" {
			t.Errorf("%s writes a models.Usage by hand. Its counts are not taken for the provider's: use models.NewUsage", name)
		}
		if name := strings.TrimPrefix(filepath.ToSlash(path), "../"); assigned.Match(source) && ownCounts[name] == "" && !strings.HasPrefix(name, "models/") {
			t.Errorf("%s sets a token count by hand. On a models.Usage it is not taken for the provider's: use models.NewUsage", name)
		}
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
}
