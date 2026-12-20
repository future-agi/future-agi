package clickhouse25exporter

import (
	"context"
	"encoding/json"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/pricingname"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

const savedNamesProject = "11111111-2222-4333-8444-555555555555"

// savedNamesSpan is one LLM span with token counts in savedNamesProject.
func savedNamesSpan() (ptrace.Traces, ptrace.Span) {
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("fi.project_id", savedNamesProject)
	rs.Resource().Attributes().PutStr("service.name", "saved-names-test")
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	now := time.Now()
	sp.SetName("chat")
	sp.SetTraceID(pcommon.TraceID{0xaa, 1})
	sp.SetSpanID(pcommon.SpanID{0xbb, 1})
	sp.SetStartTimestamp(pcommon.NewTimestampFromTime(now))
	sp.SetEndTimestamp(pcommon.NewTimestampFromTime(now.Add(time.Second)))
	sp.Attributes().PutInt("gen_ai.usage.input_tokens", 1000)
	sp.Attributes().PutInt("gen_ai.usage.output_tokens", 500)
	return td, sp
}

// saveNames records td's spans as the server does before the scrub.
func saveNames(td ptrace.Traces) *pricingname.SavedNames {
	saved := pricingname.NewSavedNames()
	saved.Save([]string{savedNamesProject}, []ptrace.ResourceSpans{td.ResourceSpans().At(0)})
	return saved
}

func convertSavedNames(ctx context.Context, t *testing.T, td ptrace.Traces, pr Pricer) map[string]any {
	t.Helper()
	rows, _, err := ConvertWithIdentities(ctx, td, pr)
	if err != nil || len(rows) != 1 {
		t.Fatalf("convert: %d rows, %v", len(rows), err)
	}
	return rows[0]
}

// A model name the scrub masked is priced from the name saved before the
// scrub; the row stores the scrubbed value and nothing of the saved name.
func TestSavedNamePricesMaskedModel(t *testing.T) {
	td, sp := savedNamesSpan()
	sp.Attributes().PutStr("gen_ai.request.model", "gpt-4o")
	saved := saveNames(td)
	sp.Attributes().PutStr("gen_ai.request.model", "<EMAIL_ADDRESS>") // as the scrub leaves it

	pr := newRecordingPricer(t)
	row := convertSavedNames(pricingname.WithSavedNames(context.Background(), saved), t, td, pr)
	if !slices.Equal(pr.models, []string{"gpt-4o"}) {
		t.Fatalf("pricer was asked %q, want only the saved name", pr.models)
	}
	want, ok := pr.inner.TokenCost(context.Background(), "", "gpt-4o", 1000, 500, savedNamesProject)
	if !ok || want <= 0 || row["cost"] != want {
		t.Fatalf("cost = %v, want the saved name's price %v", row["cost"], want)
	}
	if row["model"] != "<EMAIL_ADDRESS>" {
		t.Fatalf("model column = %v, want the scrubbed value", row["model"])
	}
	if attrs, _ := row["attrs_string"].(map[string]string); attrs["gen_ai.request.model"] != "<EMAIL_ADDRESS>" {
		t.Fatal("stored attribute is not the scrubbed value")
	}
	b, err := json.Marshal(row)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(b), "gpt-4o") {
		t.Fatal("the row carries the saved name")
	}
}

// The saved provider, not the scrubbed one, decides OpenRouter pricing.
func TestSavedNameProviderDrivesOpenRouterPricing(t *testing.T) {
	td, sp := savedNamesSpan()
	sp.Attributes().PutStr("gen_ai.provider.name", "openrouter")
	sp.Attributes().PutStr("gen_ai.request.model", "openai/gpt-4o")
	saved := saveNames(td)
	sp.Attributes().PutStr("gen_ai.provider.name", "<ORGANIZATION>")
	sp.Attributes().PutStr("gen_ai.request.model", "<ORGANIZATION>")

	pr := newRecordingPricer(t)
	row := convertSavedNames(pricingname.WithSavedNames(context.Background(), saved), t, td, pr)
	if !slices.Equal(pr.openRouterModels, []string{"openai/gpt-4o"}) || !slices.Equal(pr.models, []string{"openai/gpt-4o"}) {
		t.Fatalf("pricer was asked %q (OpenRouter %q), want the saved slug as OpenRouter traffic", pr.models, pr.openRouterModels)
	}
	if row["provider"] != "<ORGANIZATION>" {
		t.Fatalf("provider column = %v, want the scrubbed value", row["provider"])
	}
}

// A span that had no model name before the scrub is not priced from the
// token the scrub stored under a model key.
func TestSavedNameWithoutModelIsNotPricedFromToken(t *testing.T) {
	td, sp := savedNamesSpan()
	sp.Attributes().PutInt("gen_ai.request.model", 4111111111111111)
	saved := saveNames(td)
	sp.Attributes().PutStr("gen_ai.request.model", "<CREDIT_CARD>")

	pr := newRecordingPricer(t)
	row := convertSavedNames(pricingname.WithSavedNames(context.Background(), saved), t, td, pr)
	if !slices.Equal(pr.models, []string{""}) || row["cost"] != 0.0 || row["model"] != "<CREDIT_CARD>" {
		t.Fatalf("pricer was asked %q, cost %v, model %v", pr.models, row["cost"], row["model"])
	}
}

// Without a record for the span (no record, or one for another project with
// the same IDs), the span is priced from its attributes as before.
func TestSavedNameOnlyForItsSpan(t *testing.T) {
	td, sp := savedNamesSpan()
	sp.Attributes().PutStr("gen_ai.request.model", "gpt-4o-mini")
	other := pricingname.NewSavedNames()
	elsewhere, _ := savedNamesSpan()
	elsewhere.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr("gen_ai.request.model", "gpt-4o")
	other.Save([]string{"another-project"}, []ptrace.ResourceSpans{elsewhere.ResourceSpans().At(0)})

	for name, ctx := range map[string]context.Context{
		"no record":         context.Background(),
		"another project's": pricingname.WithSavedNames(context.Background(), other),
	} {
		pr := newRecordingPricer(t)
		convertSavedNames(ctx, t, td, pr)
		if !slices.Equal(pr.models, []string{"gpt-4o-mini"}) {
			t.Fatalf("%s: pricer was asked %q", name, pr.models)
		}
	}
}
