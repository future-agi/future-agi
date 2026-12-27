package admission

import (
	"encoding/json"
	"math"
	"regexp"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/mediabound"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tokenizer"
)

const (
	// What a chat template and the rendering of tool definitions add to the
	// text. Assumed: OpenAI's one public template adds 68 tokens to a call with
	// one message, and no other maker publishes its own.
	templateTokens, messageTokens, toolTokens = 512, 16, 1_024
	// Additional hidden system-prompt tokens added by provider-defined
	// computer and browser toolsets above the baseline toolTokens allowance.
	computerToolsetTokens = 4_500
	browserToolsetTokens  = 6_600
	// unknownImageTokens is the image of a model without a published size.
	// Calculated, December 2026: 30,000 patches, the most OpenAI's API takes,
	// times 2.46, its highest factor for a model.
	unknownImageTokens = 73_801
	// unknownFileTokens is a document, audio or video. It is a guess: 50 pages.
	unknownFileTokens = unknownPages * mediabound.PageTokens
	unknownPages      = 50
	// pdfPageBytes makes pages of a PDF that is in the request, at most the 50.
	// Measured on 23 public PDFs, December 2026: from 1,664 bytes a page, and most
	// have far more.
	pdfPageBytes = 2_500
)

// CreditBound raises est to the most that rc's hop to row can cost when it is
// sent with an output limit of output tokens (the caller's own limit wins). A
// call that ends without usage is still charged what est charges for one. est
// is the hop's WorstCase; budgets and the spend guard keep using that. An owned
// or inclusive price has its own bound and stays as it is, and so does a call
// without a chat request or a price. The prompt is sized once for all the limits
// that a caller tries.
//
// A price that the gateway cannot read (UnknownPrice) is not covered.
func CreditBound(rc *models.RequestContext, providerID string, row mediabound.ModelRow, prices models.PriceLookup, markupBps int) func(est Estimate, output int) Estimate {
	prompt := sync.OnceValue(func() promptSize {
		size, search := mostPrompt(rc.FirstForm(providerID, row.ID), row, CountPDFs(&rc.Billing)), mediabound.SearchOf(row.ID)
		size.searches = search.Requests
		if search.WholeContext {
			size.text = max(size.text, row.ContextLength-size.audio)
		}
		return size
	})
	return func(est Estimate, output int) Estimate {
		if rc.Request == nil || !est.Priced || est.Inclusive {
			return est
		}
		return raise(est, rc.Request, prompt(), HopCards(rc, providerID, row.ID, prices), markupBps, output)
	}
}

func raise(est Estimate, req *models.ChatCompletionRequest, size promptSize, cards []models.PriceCard, markupBps, output int) Estimate {
	usd, ok := mostUSD(cards, size, float64(billing.OutputCap(req, output))*float64(billing.Choices(req)))
	if !ok {
		return est
	}
	owed := est.Micros
	if est.UnansweredMicros != nil {
		owed = min(owed, *est.UnansweredMicros)
	}
	est.UnansweredMicros = &owed
	est.Micros = max(est.Micros, billing.WithMarkup(usd, markupBps))
	for _, card := range cards {
		est.FeeMicros = max(est.FeeMicros, billing.WithMarkup(size.fees(card), markupBps))
	}
	return est
}

// mostUSD is the most that a prompt of size and out output tokens cost on any
// of cards. ok is false for an inclusive card, which has its own bound.
func mostUSD(cards []models.PriceCard, size promptSize, out float64) (usd float64, ok bool) {
	for _, set := range cards {
		if set.Inclusive != nil {
			return 0, false
		}
		for _, card := range set.Reachable(func() int { return size.text + size.audio }) {
			text := max(card.Prompt, card.CacheWrite)
			if size.hourWrite {
				text = max(text, card.CacheWrite1h)
			}
			if size.halfDay {
				text = max(text, card.CacheWrite1h, models.HalfDayWrites*card.CacheWrite)
			}
			if size.media {
				text = max(text, card.ImageToken)
			}
			usd = max(usd, float64(size.text)*text+float64(size.audio)*max(text, card.Audio)+
				out*max(card.DearestOutput(), card.Reasoning)+card.Request+size.fees(set))
		}
	}
	return usd, true
}

// Hop is what one attempt is sent to and charged at.
type Hop struct {
	Cards []models.PriceCard
	// Tiered, when set, is the price of a call of that size where Cards do not
	// show that the rates depend on the prompt's length.
	Tiered func(promptTokens, completionTokens int) (usd float64, ok bool)
	// Written, when set, is the most for a prompt of up to that size that is all
	// written to the cache, for one hour or for 12 when said so.
	Written   func(promptTokens, completionTokens int, hour, halfDay bool) (usd float64)
	MarkupBps int
	// Row has a context length only when the provider refuses a longer prompt.
	// Context is the length that a part of unknown size counts as.
	Row     mediabound.ModelRow
	Context int
	// Search is what the model searches by itself, and SearchUSD the most for one
	// search where Cards have no price for it.
	Search    mediabound.Search
	SearchUSD float64
	// Pages counts the pages of a PDF that the request carries (CountPDFs), nil for
	// not known. Only a fee is made from it.
	Pages func(data []byte) (pages int, known bool)
	// Reading is the Fees.Reading of the request, for UsageCost.
	Reading int64
}

// Fees is the part of every cost of SureBound that is for searches and for reading
// files. Reading is the second one alone, without our markup.
type Fees struct{ Total, Reading int64 }

// SureBound is the most that req can cost on hop, for each number of output
// tokens. CreditBound guesses the size of some parts, which is enough for a hold.
// This is for a promise: such a part counts as the whole context, and ok is false
// when that is not known, or when the number of searches is only a guess.
func SureBound(req *models.ChatCompletionRequest, hop Hop) (cost func(output int) int64, fees Fees, ok bool) {
	if hop.Search.Guessed {
		return nil, fees, false
	}
	size := mostPrompt(req, hop.Row, hop.Pages)
	size.fee, size.searches, size.searchUSD = size.mostFee, hop.Search.Requests, hop.SearchUSD
	if size.guessed && hop.free() {
		size.guessed = false
	}
	if size.guessed {
		if hop.Context <= 0 {
			return nil, fees, false
		}
		if size.audio > 0 {
			size.text, size.audio = 0, hop.Context
		} else {
			size.text = hop.Context
		}
	}
	fees.Reading = size.fee
	for _, card := range hop.Cards {
		fees.Total = max(fees.Total, billing.WithMarkup(size.fees(card), hop.MarkupBps))
	}
	answers := billing.Choices(req)
	return func(output int) int64 { return hop.most(size, output*answers) }, fees, true
}

// UncountedPDFs is the kinds of the files for which SureBound counts the most pages.
func UncountedPDFs(req *models.ChatCompletionRequest, hop Hop) map[models.FileKind]bool {
	if !hop.Row.NoFiles {
		return nil
	}
	return mostPrompt(req, hop.Row, hop.Pages).uncounted
}

// UsageCost is the most that a call with this usage is charged on hop. No usage says
// whether a file was read for a fee, so the fee counts.
func (hop Hop) UsageCost(usage *models.Usage) int64 {
	size := promptSize{text: usage.PromptTokens, media: true, hourWrite: true, searches: hop.Search.Requests, searchUSD: hop.SearchUSD, fee: hop.Reading}
	if usage.ServerToolUse != nil {
		size.searches = max(size.searches, usage.ServerToolUse.WebSearchRequests)
	}
	most := hop.most(size, usage.CompletionTokens)
	if usage.Cost != nil {
		most = max(most, billing.WithMarkup(*usage.Cost, hop.MarkupBps))
	}
	return most
}

func (hop Hop) most(size promptSize, out int) int64 {
	usd, _ := mostUSD(hop.Cards, size, float64(out))
	if hop.Tiered != nil && len(hop.Cards) > 0 {
		if tiered, ok := hop.Tiered(size.text+size.audio, out); ok {
			usd = max(usd, tiered*dearest(hop.Cards[0], size)+size.fees(hop.Cards[0]))
		}
	}
	if hop.Written != nil && len(hop.Cards) > 0 {
		written := hop.Written(size.text+size.audio, out, false, false)
		if size.hourWrite || size.halfDay {
			written = max(written, hop.Written(size.text+size.audio, out, size.hourWrite, size.halfDay))
		}
		usd = max(usd, written+size.fees(hop.Cards[0]))
	}
	return billing.WithMarkup(usd, hop.MarkupBps)
}

// dearest is how much more than its two base rates a card can charge for a token.
func dearest(card models.PriceCard, size promptSize) float64 {
	over := func(rate, base float64) float64 {
		if base <= 0 {
			return 1
		}
		return max(rate/base, 1)
	}
	in := max(card.CacheWrite, card.Audio)
	if size.hourWrite {
		in = max(in, card.CacheWrite1h)
	}
	return max(over(in, card.Prompt), over(max(card.DearestOutput(), card.Reasoning), card.Completion))
}

func (hop Hop) free() bool {
	return hop.most(promptSize{text: 1e6, audio: 1e6, media: true, hourWrite: true, searches: hop.Search.Requests, searchUSD: hop.SearchUSD}, 1e6) == 0
}

// HopCards is the cards that WorstCase estimates the hop from.
func HopCards(rc *models.RequestContext, providerID, model string, prices models.PriceLookup) []models.PriceCard {
	var cards []models.PriceCard
	for _, ref := range rc.Billing.EndpointSet {
		cards = append(cards, ref.Price)
	}
	if len(cards) > 0 {
		return cards
	}
	if card := rc.Billing.ReservePrice; card != nil {
		return []models.PriceCard{*card}
	}
	if prices != nil {
		if card, ok := prices(providerID, model, rc.Billing.EndpointID); ok {
			return []models.PriceCard{card}
		}
	}
	return nil
}

type promptSize struct {
	text, audio int
	// media is set for a part that is not text, hourWrite when the caller asks
	// for a cache write that is kept for one hour, halfDay for one of 12 hours.
	media, hourWrite, halfDay bool
	// guessed is set for a part whose size is not published.
	guessed bool
	// searches is how many the model runs by itself, each at the price of the card
	// or at searchUSD, the higher one.
	searches  int
	searchUSD float64
	// fee is what reading the files costs beside their tokens, in micros without our
	// markup, and mostFee the same with the most pages for a file whose pages are not
	// known.
	fee, mostFee int64
	// uncounted has the kind of each file whose pages are not known. A PDF that could
	// not be read to its end is an UnreadPDF there.
	uncounted map[models.FileKind]bool
}

// fees is what the call costs beside its tokens and the price for each request.
func (size promptSize) fees(card models.PriceCard) float64 {
	return float64(size.searches)*max(card.WebSearch, size.searchUSD) + float64(size.fee)/1e6
}

// CountPDFs returns a function that counts the pages of the PDFs of one request, in
// their order. The counts are kept in b, so a call with many hops reads a file once.
func CountPDFs(b *models.BillingState) func(data []byte) (pages int, known bool) {
	var budget *mediabound.PDFBudget
	next := 0
	return func(data []byte) (int, bool) {
		if next >= len(b.PDFs) || b.PDFs[next].Size != len(data) {
			if budget == nil {
				budget = mediabound.NewPDFBudget()
			}
			pages, known := mediabound.PDFPages(data, budget)
			b.PDFs = append(b.PDFs[:next:next], models.PDFCount{Size: len(data), Pages: pages, Known: known})
		}
		next++
		return b.PDFs[next-1].Pages, b.PDFs[next-1].Known
	}
}

// mostPrompt is the most tokens that req's prompt can count as, at most the
// model's context: a provider refuses a longer one. count is as Hop.Pages.
func mostPrompt(req *models.ChatCompletionRequest, row mediabound.ModelRow, count func(data []byte) (int, bool)) promptSize {
	size := promptSize{text: templateTokens + messageTokens*len(req.Messages), hourWrite: req.AsksHourWrite()}
	add := func(part models.ContentPartSummary, content json.RawMessage) {
		b, known := mediabound.MediaBound(part, row)
		if !known {
			b, size.guessed = unknownPart(part), true
		}
		if part.File != models.NoPDF {
			pages, counted, kind := 0, false, part.File
			if kind == models.CountablePDF && count != nil {
				pages, counted = count(content[part.PDFStart:part.PDFEnd])
			}
			most := pages
			if !counted {
				pages, most = max(pages, unknownPages), math.MaxInt
				if size.uncounted == nil {
					size.uncounted = map[models.FileKind]bool{}
				}
				size.uncounted[max(kind, models.UnreadPDF)] = true
			}
			if kind == models.CountablePDF { // the caller wrote the file, so its count only raises the size
				b.Tokens = max(b.Tokens, mediabound.PDFBound(pages, row).Tokens-b.AudioTokens)
			}
			size.fee += mediabound.ReadingFeeMicros(pages, row)
			size.mostFee += mediabound.ReadingFeeMicros(most, row)
		}
		size.media = true
		size.text, size.audio = size.text+b.Tokens, size.audio+b.AudioTokens
	}
	rest := *req
	rest.Messages = make([]models.Message, len(req.Messages))
	for i, m := range req.Messages {
		rest.Messages[i] = m
		rest.Messages[i].Content = nil
		size.hourWrite = size.hourWrite || hourWrite.Match(m.Content)
		size.halfDay = size.halfDay || halfDay.Match(m.Content)
		if m.Audio != nil { // an earlier answer, by its id
			add(models.ContentPartSummary{Type: "audio"}, nil)
		}
		content := m.ParsedContent()
		switch content.Kind {
		case models.ContentKindString:
			size.text += tokenizer.MostTokens(row.ID, content.Text)
		case models.ContentKindParts:
			for _, part := range content.Parts {
				switch {
				case !part.ValidObject:
					size.text += part.RawLen
				case part.Type == "text" || part.Type == "refusal":
					size.text += tokenizer.MostTokens(row.ID, part.Text) + max(0, part.RawLen-len(part.Text))
				default:
					add(part, m.Content)
				}
			}
		default:
			size.text += tokenizer.MostTokensJSON(row.ID, string(m.Content))
		}
	}
	size.text += toolOverheadTokens(req)
	body, err := json.Marshal(rest)
	if err != nil {
		size.text = math.MaxInt32
	} else {
		size.text += tokenizer.MostTokensJSON(row.ID, string(body))
		size.hourWrite = size.hourWrite || hourWrite.Match(body)
		size.halfDay = size.halfDay || halfDay.Match(body)
	}
	if row.ContextLength > 0 {
		size.audio = min(size.audio, row.ContextLength)
		size.text = min(size.text, row.ContextLength-size.audio)
	}
	return size
}

// hourWrite is the "ttl": "1h" of a cache_control, in each way that JSON can
// write it. The same text in a message has escaped quotes.
var hourWrite = regexp.MustCompile(`"(?:1|\\u0031)(?:h|\\u0068)"`)

// halfDay is the "ttl": "12h" of OpenAI's cache.
var halfDay = regexp.MustCompile(`"(?:1|\\u0031)(?:2|\\u0032)(?:h|\\u0068)"`)

// document is a media type whose file is billed as text.
var document = regexp.MustCompile(`^(?:text/|image/|document/|application/(?:pdf|json|xml|rtf|msword|vnd\.(?:ms-(?:excel|powerpoint|word)|openxmlformats|oasis)))`)

// toolOverheadTokens returns the hidden prompt token allowance for tools,
// legacy functions, or response_format on req. Provider-defined computer and
// browser toolsets add larger system definitions than standard function tools.
func toolOverheadTokens(req *models.ChatCompletionRequest) int {
	if len(req.Tools) == 0 && len(req.Extra["functions"]) == 0 && req.ResponseFormat == nil {
		return 0
	}
	overhead := toolTokens
	var hasComputer, hasBrowser bool
	for _, t := range req.Tools {
		kind := strings.ToLower(t.Type)
		if strings.HasPrefix(kind, "computer_") || kind == "computer" {
			hasComputer = true
		}
		if strings.HasPrefix(kind, "browser_") || kind == "browser" || strings.HasPrefix(kind, "web_browser_") {
			hasBrowser = true
		}
	}
	if hasComputer {
		overhead += computerToolsetTokens
	}
	if hasBrowser {
		overhead += browserToolsetTokens
	}
	return overhead
}

// unknownPart is the one place for a part without a published size. What can
// carry sound is priced as audio too: a video, and a file or a part of a type
// that is not known here.
func unknownPart(part models.ContentPartSummary) mediabound.Bound {
	switch mediabound.Kind(part) {
	case "image":
		return mediabound.Bound{Tokens: unknownImageTokens}
	case "": // its text may reach the model as it is
		return mediabound.Bound{AudioTokens: max(unknownFileTokens, part.RawLen)}
	case "file":
		if part.InlineText > 0 || part.InlinePDF > 0 {
			tokens := part.InlineText // a token is at least one byte
			if part.InlinePDF > 0 {
				pages := (part.InlinePDF + pdfPageBytes - 1) / pdfPageBytes
				tokens = max(tokens, min(pages*mediabound.PageTokens, unknownFileTokens))
			}
			return mediabound.Bound{Tokens: tokens}
		}
		if document.MatchString(part.MediaType) {
			return mediabound.Bound{Tokens: unknownFileTokens}
		}
	}
	return mediabound.Bound{AudioTokens: unknownFileTokens}
}
