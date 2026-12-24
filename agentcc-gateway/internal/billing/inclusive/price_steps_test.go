package inclusive

import (
	"encoding/json"
	"fmt"
	"math/big"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestBoundCoversStepsAndImageOutput(t *testing.T) {
	const id, context = "google/gemini-3.1-pro-preview", 1000000
	bound := func(lines, content string) int64 {
		t.Helper()
		all, err := catalog.ParseOpenRouter([]byte(fmt.Sprintf(`{"data":[{"id":%q,"context_length":%d,
			"architecture":{"output_modalities":["text","image"]},
			"pricing":{"prompt":"0.000002","completion":"0.000012","image":"0.000002","input_cache_read":"0.0000002"%s}}]}`, id, context, lines)))
		if err != nil {
			t.Fatal(err)
		}
		all[id].InclusiveEnabled = true
		q := all[id].InclusivePrice(catalog.SourceOpenRouter)
		if q == nil {
			t.Fatalf("no quote with %s", lines)
		}
		out := 1000
		hold, err := Bound(&models.ChatCompletionRequest{Model: id, MaxTokens: &out,
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(content)}}}, q)
		if err != nil {
			t.Fatal(err)
		}
		return hold
	}
	want := func(input, output string, images int64, image string) int64 {
		rat := func(s string, n int64) *big.Rat {
			r, _ := new(big.Rat).SetString(s)
			return r.Mul(r, big.NewRat(n, 1))
		}
		usd := rat(input, context)
		usd.Add(usd, rat(output, 1000)).Add(usd, rat(image, images))
		_, hold, _ := charge(usd)
		return hold
	}
	long := `"` + strings.Repeat("a", 200001) + `"`
	const step = `,"overrides":[{"min_prompt_tokens":200000,"prompt":"0.000004","completion":"0.000018","image":"0.000004"},{"min_prompt_tokens":300000,"prompt":"0.000001"}]`
	for _, tc := range []struct {
		name, lines, content string
		want                 int64
	}{
		{"below the step", step, `"hello"`, want("0.000002", "0.000012", 0, "0")},
		{"above the step", step, long, want("0.000004", "0.000018", 0, "0")},
		{"an image", step, `[{"type":"image_url","image_url":{"url":"https://example.com/a.png"}}]`, want("0.000004", "0.000018", 1, "0.000004")},
		{"image output", `,"image_output":"0.00012"`, `"hello"`, want("0.000002", "0.00012", 0, "0")},
	} {
		if got := bound(tc.lines, tc.content); got != tc.want {
			t.Errorf("%s: hold %d, want %d", tc.name, got, tc.want)
		}
	}
}
