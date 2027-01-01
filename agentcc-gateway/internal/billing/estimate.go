package billing

import (
	"encoding/json"
	"math"
	"slices"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tokenizer"
)

const (
	microsPerUSD = 1_000_000
	bpsDenom     = 10_000
)

// EstimateWorstCaseMicros is the most a chat request can cost on price, in
// micros, with the markup: ceil((input_tokens × prompt + out_cap × completion
// + request_fee) × (10000 + markupBps) / 10000). out_cap is the request's
// max_tokens or max_completion_tokens (the larger when both are set), else
// defaultMaxOut, which the caller sets to min(the model's max output, the
// org's managed_models.default_max_tokens_estimate or
// managed.reserve_default_output_tokens). The credits plugin holds a managed
// request at this amount; agent budgets reuse it. A card with steps is held at
// the dearest one the prompt can reach, and output at the dearest kind.
func EstimateWorstCaseMicros(req *models.ChatCompletionRequest, price models.PriceCard, markupBps int, defaultMaxOut int) int64 {
	return sizeOf(req, defaultMaxOut).worstCase(price, markupBps)
}

// chatSize is what a request can use. It is read once for all the cards of an
// endpoint set.
type chatSize struct {
	in, out   float64
	reachable func(models.PriceCard) []models.PriceCard
}

func sizeOf(req *models.ChatCompletionRequest, defaultMaxOut int) chatSize {
	return chatSize{in: float64(EstimateInputTokens(req)), out: float64(OutputCap(req, defaultMaxOut)) * float64(Choices(req)), reachable: Reachable(req)}
}

// Choices is the number of answers that req asks for.
func Choices(req *models.ChatCompletionRequest) int {
	if req == nil || req.N == nil {
		return 1
	}
	return max(*req.N, 1)
}

// Reachable is the cards of a price that req can be charged by. A hold on
// credits counts the prompt at the most it can be, so that it covers the
// charge. An estimate for an own key counts it as the rest of the estimate
// does: a budget must not refuse a call for a price its prompt is far below.
func Reachable(req *models.ChatCompletionRequest) func(models.PriceCard) []models.PriceCard {
	most := sync.OnceValue(req.MaxPromptTokens)
	counted := sync.OnceValue(func() int { return EstimateInputTokens(req) })
	return func(price models.PriceCard) []models.PriceCard {
		if price.OwnKey {
			return price.Reachable(counted)
		}
		return price.Reachable(most)
	}
}

func (s chatSize) worstCase(price models.PriceCard, markupBps int) int64 {
	usd := 0.0
	for _, card := range s.reachable(price) {
		usd = max(usd, s.in*card.Prompt+s.out*card.DearestOutput()+card.Request)
	}
	return WithMarkup(usd, markupBps)
}

// WithMarkup is usd with the markup, in micros rounded up.
func WithMarkup(usd float64, markupBps int) int64 {
	if !(usd > 0) {
		return 0
	}
	if markupBps < 0 {
		markupBps = 0
	}
	micros := usd * microsPerUSD * float64(bpsDenom+markupBps) / bpsDenom
	// Snap to a millionth of a micro first, so float error cannot push an
	// exact amount over the next whole micro (15130 must not become 15131).
	micros = math.Round(micros*1e6) / 1e6
	if micros >= math.MaxInt64/2 {
		return math.MaxInt64 / 2
	}
	return int64(math.Ceil(micros))
}

// EstimateInputTokens is the request's prompt size in tokens: its messages
// (tokenizer.EstimateTokens) and its tool definitions (tools, and the legacy
// functions), about four bytes of JSON to a token. With req.CountDense it is
// EstimateDenseInputTokens.
func EstimateInputTokens(req *models.ChatCompletionRequest) int {
	if req != nil && req.CountDense {
		return EstimateDenseInputTokens(req)
	}
	return inputTokens(req, tokenizer.EstimateTokens)
}

// EstimateDenseInputTokens is EstimateInputTokens with the messages counted by
// tokenizer.EstimateDenseTokens. It is for a prompt that has to fit in a
// model's context beside an output limit, and for a strict budget; other holds
// and prices take EstimateInputTokens.
func EstimateDenseInputTokens(req *models.ChatCompletionRequest) int {
	return inputTokens(req, tokenizer.EstimateDenseTokens)
}

func inputTokens(req *models.ChatCompletionRequest, messages func([]models.Message) int) int {
	if req == nil {
		return 0
	}
	n := messages(req.Messages)
	if len(req.Tools) > 0 {
		if b, err := json.Marshal(req.Tools); err == nil {
			n += (len(b) + 3) / 4
		}
	}
	if functions := req.Extra["functions"]; len(functions) > 0 {
		n += (len(functions) + 3) / 4
	}
	if req.ResponseFormat != nil {
		if b, err := json.Marshal(req.ResponseFormat); err == nil {
			n += (len(b) + 3) / 4
		}
	}
	return n
}

// OutputCap is the most output tokens the request can be billed for: its
// max_tokens or max_completion_tokens, the larger when both are set, else
// defaultMaxOut.
func OutputCap(req *models.ChatCompletionRequest, defaultMaxOut int) int {
	out := 0
	if req != nil {
		if req.MaxTokens != nil && *req.MaxTokens > out {
			out = *req.MaxTokens
		}
		if req.MaxCompletionTokens != nil && *req.MaxCompletionTokens > out {
			out = *req.MaxCompletionTokens
		}
	}
	if out > 0 {
		return out
	}
	if defaultMaxOut < 0 {
		return 0
	}
	return defaultMaxOut
}

// DefaultMaxOut is the output a request with no max_tokens is held for:
// min(modelMaxOut, configured), where a model max output of 0 is unknown and
// leaves configured.
func DefaultMaxOut(modelMaxOut, configured int) int {
	if modelMaxOut > 0 && (configured <= 0 || modelMaxOut < configured) {
		return modelMaxOut
	}
	return configured
}

// MinOrgDefaultMaxOut is the least output an org's
// managed_models.default_max_tokens_estimate holds a managed request with no
// max_tokens for: a quarter of the gateway's 4096 default
// (managed.reserve_default_output_tokens), so an org can still lower its
// holds fourfold for a small balance. A request that wants a smaller hold
// sends max_tokens, which is never floored. Below it, a request held for a
// handful of output tokens could still run to the model's full output.
// The Django contract's minimum
// (api_contracts/gateway/agentcc-admin.schema.json) is the same number.
const MinOrgDefaultMaxOut = 1024

// OrgDefaultMaxOut is an org's stored default_max_tokens_estimate as a hold
// uses it: 0 (unset) when stored is 0 or less, otherwise at least
// MinOrgDefaultMaxOut. A config stored before the floor holds the floor.
func OrgDefaultMaxOut(stored int) int {
	if stored <= 0 {
		return 0
	}
	return max(stored, MinOrgDefaultMaxOut)
}

// HighestCard returns the card in set with the highest worst-case estimate
// for req, and that estimate: a managed request whose upstream may serve it
// from any endpoint in the set is held at the dearest. ok is false
// for an empty set or any card that cannot represent a managed charge.
func HighestCard(set []models.EndpointRef, req *models.ChatCompletionRequest, markupBps, defaultMaxOut int) (card models.PriceCard, micros int64, ok bool) {
	size := sizeOf(req, defaultMaxOut)
	for i, ref := range set {
		if !ref.Price.Billable() {
			return models.PriceCard{}, 0, false
		}
		m := size.worstCase(ref.Price, markupBps)
		if i == 0 || m > micros {
			card, micros, ok = ref.Price, m, true
		}
	}
	return card, micros, ok
}

// UnansweredMicros is what a call held at hold for the dearest card in set is
// charged when it was sent and its usage is never known: the highest estimate
// at the base text prices. The price steps and the dearer kinds of output
// raise the hold because they may apply; nothing shows that they did. nil
// means that the hold is the charge.
func UnansweredMicros(set []models.EndpointRef, req *models.ChatCompletionRequest, hold int64, markupBps, defaultMaxOut int) *int64 {
	base, lower := make([]models.PriceCard, len(set)), false
	for i, ref := range set {
		base[i] = ref.Price
		base[i].Steps, base[i].ImageOutput, base[i].AudioOutput = nil, 0, 0
		lower = lower || ref.Price.Steps != nil || ref.Price.DearestOutput() > ref.Price.Completion
	}
	if !lower {
		return nil
	}
	size, most := sizeOf(req, defaultMaxOut), int64(0)
	for _, card := range base {
		most = max(most, size.worstCase(card, markupBps))
	}
	most = min(most, hold)
	return &most
}

// LongPromptReason is what a refusal on an estimate says when LongPrompt holds.
const LongPromptReason = "This request's estimated cost uses the model's higher price for long prompts: by our count, the prompt may be that long."

// LongPrompt reports whether micros, req's worst case on price, would be lower
// without the prices that start at a prompt size.
func LongPrompt(req *models.ChatCompletionRequest, price models.PriceCard, micros int64, markupBps, defaultMaxOut int) bool {
	if price.Steps == nil {
		return false
	}
	steps := slices.DeleteFunc(slices.Clone(price.Steps.List), func(s models.PriceStep) bool { return s.MinPromptTokens > 0 })
	if len(steps) == len(price.Steps.List) {
		return false
	}
	price.Steps = &models.PriceSteps{List: steps}
	return EstimateWorstCaseMicros(req, price, markupBps, defaultMaxOut) < micros
}

// USDToMicros is usd in whole micros, rounded half up; 0 for a non-positive
// or non-finite amount.
func USDToMicros(usd float64) int64 {
	if !(usd > 0) || math.IsInf(usd, 1) {
		return 0
	}
	m := math.Round(usd*microsPerUSD*1e6) / 1e6
	if m >= math.MaxInt64/2 {
		return math.MaxInt64 / 2
	}
	return int64(math.Floor(m + 0.5))
}

// MicrosToUSD is micros in USD.
func MicrosToUSD(micros int64) float64 { return float64(micros) / microsPerUSD }
