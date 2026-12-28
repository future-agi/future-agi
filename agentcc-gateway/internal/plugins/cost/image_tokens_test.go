package cost

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const pictureUsage = `{"input_tokens":50,"output_tokens":1056,"total_tokens":1106,"input_tokens_details":{"text_tokens":30,"image_tokens":20}}`

// pictureCost is what a picture call is recorded at. usage is the provider's, "" for none.
func pictureCost(t *testing.T, p *Plugin, model, usage string, change func(*models.RequestContext)) (cost, source string) {
	t.Helper()
	rc := modalityRC("image", model)
	rc.ImageRequest = &models.ImageRequest{Model: model}
	answer := `{"created":1,"data":[{"b64_json":"a"},{"b64_json":"b"}]`
	if usage != "" {
		answer += `,"usage":` + usage
	}
	rc.ImageResponse = &models.ImageResponse{}
	if err := json.Unmarshal([]byte(answer+"}"), rc.ImageResponse); err != nil {
		t.Fatal(err)
	}
	if change != nil {
		change(rc)
	}
	p.ProcessResponse(context.Background(), rc)
	return rc.Metadata["cost"], rc.Metadata["cost_source"]
}

func inUSD(amount float64) string { return fmt.Sprintf("%.6f", amount) }

// A picture on the organization's own key is recorded at the tokens that the provider
// reports, for all pictures of the call, whatever size and quality it asked for.
func TestAPictureIsRecordedAtItsTokens(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	info, ok := db.Get("gpt-image-2")
	if !ok {
		t.Fatal("no gpt-image-2 in the bundled list")
	}
	price := info.Pricing
	whole := 30*price.InputPerToken + 20*price.InputPerImageToken + 1056*price.OutputPerImageToken
	for name, tc := range map[string]struct {
		usage string
		want  float64
	}{
		"text and picture in": {pictureUsage, whole},
		"no split":            {`{"input_tokens":50,"output_tokens":1056,"total_tokens":1106}`, 50*price.InputPerToken + 1056*price.OutputPerImageToken},
		"a split of a part":   {`{"input_tokens":50,"output_tokens":1056,"input_tokens_details":{"image_tokens":20}}`, whole},
		"picture out":         {`{"input_tokens":50,"output_tokens":1056,"input_tokens_details":{"text_tokens":30,"image_tokens":20},"output_tokens_details":{"image_tokens":1056,"text_tokens":0}}`, whole},
		"a split of no form":  {`{"input_tokens":50,"output_tokens":1056,"input_tokens_details":{"text_tokens":30,"image_tokens":20},"output_tokens_details":"none"}`, whole},
	} {
		if cost, source := pictureCost(t, bundledPlugin(), "gpt-image-2", tc.usage, nil); cost != inUSD(tc.want) || source != "catalogue" {
			t.Errorf("%s: %s (%s), want %s", name, cost, source, inUSD(tc.want))
		}
	}

	// The tokens count before the table, where that has a price for the size and quality.
	info, _ = db.Get("gpt-image-1")
	price = info.Pricing
	listed := func(rc *models.RequestContext) { rc.ImageRequest.Size, rc.ImageRequest.Quality = "1024x1024", "medium" }
	table, ok := db.ImagePrice("gpt-image-1", "1024x1024", "medium")
	want := inUSD(30*price.InputPerToken + 20*price.InputPerImageToken + 1056*price.OutputPerImageToken)
	if cost, _ := pictureCost(t, bundledPlugin(), "gpt-image-1", pictureUsage, listed); !ok || cost != want || cost == inUSD(2*table) {
		t.Errorf("a size of the table: %s, want %s (the table has %s)", cost, want, inUSD(2*table))
	}

	// A model with a price of its own for text that it writes.
	info, _ = db.Get("gpt-image-1.5")
	price = info.Pricing
	cost, _ := pictureCost(t, bundledPlugin(), "gpt-image-1.5", `{"input_tokens":10,"output_tokens":300,"output_tokens_details":{"image_tokens":272,"text_tokens":28}}`, nil)
	if want = inUSD(10*price.InputPerToken + 272*price.OutputPerImageToken + 28*price.OutputPerToken); price.OutputPerToken == price.OutputPerImageToken || cost != want {
		t.Errorf("text out: %s, want %s", cost, want)
	}
}

// An svg is recorded at the tokens of its picture and those of the model that wrote it, on
// the organization's own key only.
func TestAnSVGIsRecordedWithTheModelThatWroteIt(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	const picture = 30*5e-6 + 20*8e-6 + 1056*3e-5 // pictureUsage on gpt-image-2
	table, ok := db.ImagePrice("gpt-image-1", "1024x1024", "medium")
	author, known := db.ProviderPricingAt("gpt-5.5", "openai", "", modeldb.Now())
	if !ok || !known {
		t.Fatal("the bundled list has no price")
	}
	written := 2000*author.InputPerToken + 3000*author.OutputPerToken
	if written <= 0 {
		t.Fatal("the author costs nothing")
	}
	for name, tc := range map[string]struct {
		model, usage, svg, keyType string
		want                       float64
	}{
		"both":                        {"gpt-image-2", pictureUsage, `{"model":"gpt-5.5","input_tokens":2000,"output_tokens":3000,"reasoning_tokens":1000,"total_tokens":5000}`, "byok", picture + written},
		"counts in another form":      {"gpt-image-2", pictureUsage, `{"model":"gpt-5.5","input_tokens":"2000","output_tokens":3000.0}`, "byok", picture + written},
		"a picture of the table":      {"gpt-image-1", "", `{"model":"gpt-5.5","input_tokens":2000,"output_tokens":3000}`, "byok", 2*table + written},
		"no author":                   {"gpt-image-2", pictureUsage, `{"input_tokens":2000,"output_tokens":3000}`, "byok", picture},
		"an author without a price":   {"gpt-image-2", pictureUsage, `{"model":"in-house","input_tokens":2000,"output_tokens":3000}`, "byok", picture},
		"counts below zero":           {"gpt-image-2", pictureUsage, `{"model":"gpt-5.5","input_tokens":-2000,"output_tokens":-3000}`, "byok", picture},
		"of no form":                  {"gpt-image-2", pictureUsage, `"none"`, "byok", picture},
		"none":                        {"gpt-image-2", pictureUsage, ``, "byok", picture},
		"a key that is paid to us":    {"gpt-image-1", "", `{"model":"gpt-5.5","input_tokens":2000,"output_tokens":3000}`, "managed", 2 * table},
		"a key of the platform's own": {"gpt-image-1", "", `{"model":"gpt-5.5","input_tokens":2000,"output_tokens":3000}`, "internal", 2 * table},
	} {
		cost, _ := pictureCost(t, bundledPlugin(), tc.model, tc.usage, func(rc *models.RequestContext) {
			rc.Metadata["key_type"], rc.Metadata["auth_key_id"] = tc.keyType, "k"
			rc.ImageRequest.Size, rc.ImageRequest.Quality = "1024x1024", "medium"
			if tc.svg != "" {
				rc.ImageResponse.Extra = map[string]json.RawMessage{"svg_usage": json.RawMessage(tc.svg)}
			}
		})
		if cost != inUSD(tc.want) {
			t.Errorf("%s: recorded at %s, want %s", name, cost, inUSD(tc.want))
		}
	}
}

// Without tokens that can be right the table counts, as before, and so it does for a model
// with a price per picture.
func TestAPictureWithoutTokensIsRecordedByTheTable(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	sized := func(rc *models.RequestContext) { rc.ImageRequest.Size, rc.ImageRequest.Quality = "1024x1024", "medium" }
	table, ok := db.ImagePrice("gpt-image-1", "1024x1024", "medium")
	if !ok {
		t.Fatal("no price in the table")
	}
	for _, usage := range []string{"", "null", `{}`, `{"input_tokens":50,"output_tokens":0}`, `{"input_tokens":-1,"output_tokens":5}`,
		`{"input_tokens":5,"output_tokens":5,"input_tokens_details":{"text_tokens":-5,"image_tokens":10}}`, `{"input_tokens":5,"output_tokens":5,"output_tokens_details":{"text_tokens":-5}}`} {
		if cost, _ := pictureCost(t, bundledPlugin(), "gpt-image-1", usage, sized); cost != inUSD(2*table) {
			t.Errorf("usage %s: %s, want %s", usage, cost, inUSD(2*table))
		}
	}
	flat, _ := db.ImagePrice("dall-e-3", "1024x1024", "")
	if cost, _ := pictureCost(t, bundledPlugin(), "dall-e-3", pictureUsage, func(rc *models.RequestContext) { rc.ImageRequest.Size = "1024x1024" }); cost != inUSD(2*flat) {
		t.Errorf("a price per picture: %s, want %s", cost, inUSD(2*flat))
	}
	if cost, source := pictureCost(t, bundledPlugin(), "gpt-image-2", "", nil); cost != "" || source != string(models.CostSourceUnpriced) {
		t.Errorf("neither tokens nor a price in the table: %q (%s)", cost, source)
	}
}

// What somebody pays for a picture does not change, on credits, from a prepaid balance or
// for the work of the platform's own keys: the table alone says it.
func TestAPictureThatIsPaidToUsIsChargedByTheTable(t *testing.T) {
	for payer, metadata := range map[string]map[string]string{
		"credits":  {"billing_mode": models.BillingModeManaged},
		"prepaid":  {"key_type": "managed", "auth_key_id": "k"},
		"platform": {"key_type": "internal"},
		"nobody":   {"key_type": "byok", "auth_key_id": "k"},
	} {
		for _, size := range []string{"", "1024x1024"} {
			for _, model := range []string{"gpt-image-1", "gpt-image-2"} {
				ask := func(rc *models.RequestContext) {
					maps.Copy(rc.Metadata, metadata)
					rc.ImageRequest.Size, rc.ImageRequest.Quality = size, "medium"
				}
				with, withSource := pictureCost(t, bundledPlugin(), model, pictureUsage, ask)
				without, withoutSource := pictureCost(t, bundledPlugin(), model, "", ask)
				if same := with == without && withSource == withoutSource; same == (payer == "nobody") {
					t.Errorf("%s, %s %q: %s (%s) with tokens, %s (%s) without", payer, model, size, with, withSource, without, withoutSource)
				}
			}
		}
	}
}

// A price per picture that the organization or the operator set counts before the tokens.
func TestASetPriceOfAPictureCountsBeforeItsTokens(t *testing.T) {
	perImage := 0.5
	db := modeldb.New(modeldb.BundledModels, map[string]modeldb.ModelOverride{"gpt-image-2": {Pricing: &modeldb.PricingOverride{OutputPerImage: &perImage}}})
	p := New(true, func() *modeldb.ModelDB { return db }, tenant.NewStore(), nil)
	if cost, _ := pictureCost(t, p, "gpt-image-2", pictureUsage, nil); cost != "1.000000" {
		t.Errorf("the operator's price: %s", cost)
	}
	free := 0.0
	db = modeldb.New(modeldb.BundledModels, map[string]modeldb.ModelOverride{"gpt-image-2": {Pricing: &modeldb.PricingOverride{OutputPerImage: &free}}})
	p = New(true, func() *modeldb.ModelDB { return db }, tenant.NewStore(), nil)
	if cost, source := pictureCost(t, p, "gpt-image-2", pictureUsage, nil); cost != "" {
		t.Errorf("a price of nothing: %s (%s)", cost, source)
	}
}

// Before the call a budget hears the table's price, or that the answer will tell it. It is
// recorded then, also under the name of an Azure deployment.
func TestTheAdmissionPriceOfAPicture(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	for name, tc := range map[string]struct {
		model, asked, size string
		want               PriceBasis
	}{
		"in the table":            {"gpt-image-1", "", "1024x1024", WholeCall},
		"its tokens tell it":      {"gpt-image-2", "", "1024x1024", AfterTheCall},
		"no size":                 {"gpt-image-1", "", "", AfterTheCall},
		"an Azure deployment":     {"deployment-7", "gpt-image-2", "", AfterTheCall},
		"a model nobody knows":    {"in-house", "", "", NoPrice},
		"a chat model, no tokens": {"gpt-4o", "", "", NoPrice},
	} {
		p := New(true, func() *modeldb.ModelDB { return db }, tenant.NewStore(), nil)
		rc := modalityRC("image", tc.model)
		if tc.asked != "" {
			rc.Model = tc.asked
		}
		rc.ImageRequest = &models.ImageRequest{Size: tc.size, Quality: "medium"}
		if price := p.AdmissionPrice(rc, models.AttemptPrimary, "openai", tc.model); price.Basis != tc.want {
			t.Errorf("%s: %v, want %v", name, price.Basis, tc.want)
		}
		if rc.ImageResponse != nil {
			t.Fatalf("%s: the request has an answer before the call", name)
		}
		cost, _ := pictureCost(t, p, tc.model, pictureUsage, func(rc *models.RequestContext) {
			rc.Model, rc.ResolvedModel = map[bool]string{true: tc.asked, false: tc.model}[tc.asked != ""], tc.model
		})
		if (cost != "") != (tc.want != NoPrice) {
			t.Errorf("%s: recorded at %q", name, cost)
		}
	}
}

// A model that is listed only in the second price list must be priced there as before a call:
// probing token pricing on the first list must not leave a synthetic answer behind for the
// second list to price as a single token.
func TestTheAdmissionPriceOfAPictureFromTheFallbackList(t *testing.T) {
	empty := modeldb.New(nil, nil)
	fallback := modeldb.New(modeldb.BundledModels, nil)
	table, ok := fallback.ImagePrice("gpt-image-1", "1024x1024", "medium")
	if !ok || table <= 0 {
		t.Fatal("gpt-image-1 1024x1024 medium has no price in the bundled list")
	}

	for name, tc := range map[string]struct {
		model, size, quality string
		wantBasis            PriceBasis
		wantUSD              float64
	}{
		"token-priced, no size":   {"gpt-image-2", "", "", AfterTheCall, 0},
		"token-priced, with size": {"gpt-image-2", "1024x1024", "medium", AfterTheCall, 0},
		"fixed-price in table":    {"gpt-image-1", "1024x1024", "medium", WholeCall, table},
		"table model, no size":    {"gpt-image-1", "", "medium", AfterTheCall, 0},
	} {
		t.Run(name, func(t *testing.T) {
			p := New(true, func() *modeldb.ModelDB { return empty }, tenant.NewStore(), nil)
			p.SetFallbackModelDB(func() *modeldb.ModelDB { return fallback })
			rc := modalityRC("image", tc.model)
			rc.ImageRequest = &models.ImageRequest{Size: tc.size, Quality: tc.quality}

			price := p.AdmissionPrice(rc, models.AttemptPrimary, "openai", tc.model)
			if price.Basis != tc.wantBasis {
				t.Errorf("basis = %v (usd=%.6f), want %v", price.Basis, price.USD, tc.wantBasis)
			}
			if tc.wantBasis == WholeCall && inUSD(price.USD) != inUSD(tc.wantUSD) {
				t.Errorf("usd = %s, want %s", inUSD(price.USD), inUSD(tc.wantUSD))
			}
			if tc.wantBasis == AfterTheCall && price.USD != 0 {
				t.Errorf("usd = %.6f, want 0", price.USD)
			}
			if rc.ImageResponse != nil {
				t.Fatalf("the request has an answer before the call")
			}
		})
	}
}
