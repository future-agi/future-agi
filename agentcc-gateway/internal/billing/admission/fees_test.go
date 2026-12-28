package admission

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing/mediabound"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// manyPages is the base64 of a PDF with that many pages.
func manyPages(pages int) string {
	var b strings.Builder
	b.WriteString("%PDF-1.7\n")
	for i := range pages {
		fmt.Fprintf(&b, "%d 0 obj\n<</Type/Page>>\nendobj\n", i+1)
	}
	return base64.StdEncoding.EncodeToString([]byte(b.String() + "startxref\n9\n%%EOF"))
}

func filePart(data string) string { return `{"type":"file","file":{"file_data":"` + data + `"}}` }

func requestOf(parts ...string) *models.ChatCompletionRequest {
	return &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: json.RawMessage("[" + strings.Join(parts, ",") + "]")}}}
}

const linkedPDF = "https://a.test/a.pdf"

// The fee for reading is for a PDF, or a file that can be one, on a model that takes
// no files. A promise counts the most pages where a hold counts 50.
func TestReadingFeeOfAFile(t *testing.T) {
	const page, most = 2_200, 1_000 * 2_200
	broken := base64.StdEncoding.EncodeToString([]byte("%PDF-1.7\n1 0 obj\n<</Type/Page>>\nendobj\n"))
	for _, tc := range []struct {
		name, part   string
		fee, mostFee int64
	}{
		{"a PDF of 120 pages", filePart("data:application/pdf;base64," + manyPages(120)), 120 * page, 120 * page},
		{"a PDF without a type", filePart("data:;base64," + manyPages(3)), 3 * page, 3 * page},
		{"a PDF as an image_url", `{"type":"image_url","image_url":{"url":"data:application/pdf;base64,` + manyPages(3) + `"}}`, 3 * page, 3 * page},
		{"more pages than are read", filePart(manyPages(1_200)), most, most},
		{"a PDF that is cut off", filePart(broken), 50 * page, most},
		{"a link to a PDF", filePart(linkedPDF), 50 * page, most},
		{"a link that names no type", filePart("https://a.test/a"), 50 * page, most},
		{"a file id", `{"type":"file","file":{"file_id":"file-1"}}`, 50 * page, most},
		{"a file id with a label", `{"type":"file","file":{"file_id":"file-1","format":"application/pdf"}}`, 50 * page, most},
		{"bytes of no type", filePart("data:application/octet-stream;base64,AAAA"), 50 * page, most},
		{"a text", `{"type":"text","text":"application/pdf"}`, 0, 0},
		{"a text file", filePart("data:text/plain;base64,AAAA"), 0, 0},
		{"a link to a text", filePart("https://a.test/a.txt"), 0, 0},
		{"an Office file", filePart("https://a.test/a.docx"), 0, 0},
		{"audio", `{"type":"input_audio","input_audio":{"data":"AAAA","format":"wav"}}`, 0, 0},
		{"a video", filePart("data:video/mp4;base64,AAAA"), 0, 0},
		{"an image", `{"type":"image_url","image_url":{"url":"https://a.test/a.png"}}`, 0, 0},
	} {
		for _, noFiles := range []bool{true, false} {
			fee, mostFee := tc.fee, tc.mostFee
			if !noFiles {
				fee, mostFee = 0, 0
			}
			size := mostPrompt(requestOf(tc.part), mediabound.ModelRow{ID: "a/b", NoFiles: noFiles}, CountPDFs(&models.BillingState{}))
			if size.fee != fee || size.mostFee != mostFee {
				t.Errorf("%s, NoFiles %v: fee %d and %d, want %d and %d", tc.name, noFiles, size.fee, size.mostFee, fee, mostFee)
			}
		}
	}
	two := mostPrompt(requestOf(filePart(linkedPDF), filePart(linkedPDF)), mediabound.ModelRow{ID: "a/b", NoFiles: true}, nil)
	if two.fee != 100*page || two.mostFee != 2*most {
		t.Errorf("two links: fee %d and %d, want one for each file", two.fee, two.mostFee)
	}
}

// The count of a PDF raises its size, never lowers it: the caller wrote the file.
func TestPagesOfAPDFOnlyRaiseItsSize(t *testing.T) {
	const page = mediabound.PageTokens
	lie := base64.StdEncoding.EncodeToString([]byte("%PDF-1.7\n1 0 obj\n<</Type/Pages/Count 1000000>>\nendobj\nstartxref\n9\n%%EOF"))
	broken := base64.StdEncoding.EncodeToString([]byte("%PDF-1.7\n1 0 obj\n<</Type/Page>>\nendobj\n"))
	for _, tc := range []struct {
		name, data string
		context    int
		want       int
	}{
		{"one page in 400 kB", onePage(400_000), 0, unknownFileTokens},
		{"one page in 9 kB", onePage(9_000), 0, 4 * page},
		{"120 pages", manyPages(120), 0, 120 * page},
		{"a number that is a lie", lie, 200_000, 200_000},
		{"not to be counted", broken, 0, unknownFileTokens},
	} {
		row := mediabound.ModelRow{ID: "a/b", ContextLength: tc.context}
		empty := mostPrompt(requestOf(), row, nil).text
		if tc.context > 0 {
			empty = 0
		}
		size := mostPrompt(requestOf(filePart(tc.data)), row, CountPDFs(&models.BillingState{}))
		if got := size.text - empty; got < tc.want || got > tc.want+3 || !size.guessed {
			t.Errorf("%s: %d tokens, guessed %v; want %d, and still a guess", tc.name, got, size.guessed, tc.want)
		}
	}
}

// All hops of a call count its PDFs once. Another file is counted again.
func TestPDFsAreCountedOnce(t *testing.T) {
	var b models.BillingState
	hop := func(files ...string) (pages []int) {
		count := CountPDFs(&b)
		for _, file := range files {
			n, _ := count([]byte(file))
			pages = append(pages, n)
		}
		return pages
	}
	first, second, third := manyPages(2), manyPages(30), manyPages(400)
	if got := hop(first, second); fmt.Sprint(got) != "[2 30]" {
		t.Fatalf("%v pages, want 2 and 30", got)
	}
	blank := strings.Repeat("A", len(first)) // as long as the first: a second read would find no page
	if got := hop(blank, second); fmt.Sprint(got) != "[2 30]" {
		t.Errorf("%v pages at the second hop: the files were read again", got)
	}
	clone := b.Clone()
	if got := hop(first, third); fmt.Sprint(got) != "[2 400]" {
		t.Errorf("%v pages with another second file, want 2 and 400", got)
	}
	if len(clone.PDFs) != 2 || clone.PDFs[1].Pages != 30 {
		t.Errorf("a clone has %+v, want its own counts", clone.PDFs)
	}
}

// The bounds count the fees on every way that a price takes, once.
func TestBoundsCountTheFees(t *testing.T) {
	card := models.PriceCard{Prompt: 1e-6, Completion: 1e-5}
	searches := card
	searches.WebSearch = 0.005
	row := mediabound.ModelRow{ID: "a/b", ContextLength: 100_000}
	noFiles := row
	noFiles.NoFiles = true
	same := func(in, out int) (float64, bool) { return float64(in)*1e-6 + float64(out)*1e-5, true }
	written := func(in, out int, _, _ bool) float64 { return float64(in)*1e-6 + float64(out)*1e-5 }
	one := mediabound.Search{Requests: 1}
	sure := func(req *models.ChatCompletionRequest, hop Hop) int64 {
		t.Helper()
		hop.Context = 100_000
		if hop.Row.ID == "" {
			hop.Row = row
		}
		cost, _, ok := SureBound(req, hop)
		if !ok {
			t.Fatal("no bound")
		}
		return cost(100)
	}
	hi, file := requestOf(`{"type":"text","text":"hi"}`), requestOf(filePart(linkedPDF))
	for _, tc := range []struct {
		name string
		req  *models.ChatCompletionRequest
		hop  Hop
		fees int64
	}{
		{"a price for a search that the model does not run", hi, Hop{Cards: []models.PriceCard{searches}}, 0},
		{"a search", hi, Hop{Cards: []models.PriceCard{searches}, Search: one}, 5_000},
		{"a search on the dearest endpoint", hi, Hop{Cards: []models.PriceCard{card, searches}, Search: one}, 5_000},
		{"a search without a price on the card", hi, Hop{Cards: []models.PriceCard{card}, Search: one, SearchUSD: 0.012}, 12_000},
		{"a search beside other prices", hi, Hop{Cards: []models.PriceCard{card}, Search: one, SearchUSD: 0.012, Tiered: same, Written: written}, 12_000},
		{"the markup", hi, Hop{Cards: []models.PriceCard{searches}, Search: one, MarkupBps: 500}, 5_250},
		{"a file", file, Hop{Cards: []models.PriceCard{card}, Row: noFiles, Tiered: same}, 2_200_000},
		{"a file on a model that takes files", file, Hop{Cards: []models.PriceCard{card}}, 0},
	} {
		without := Hop{Cards: []models.PriceCard{card}, MarkupBps: tc.hop.MarkupBps}
		if got := sure(tc.req, tc.hop) - sure(tc.req, without); got < tc.fees || got > tc.fees+1 {
			t.Errorf("%s: %d micros more, want %d", tc.name, got, tc.fees)
		}
	}
	if _, _, ok := SureBound(hi, Hop{Cards: []models.PriceCard{searches}, Search: mediabound.SearchOf("perplexity/sonar-deep-research"), Row: row, Context: 100_000}); ok {
		t.Error("a bound for a model whose searches nobody knows")
	}
}

// A price that is only a fee is a price: such a model is not free, so a file of
// unknown size needs a known context.
func TestAModelWithOnlyAFeeIsNotFree(t *testing.T) {
	file := requestOf(filePart(linkedPDF))
	fee := []models.PriceCard{{WebSearch: 0.005}}
	for name, tc := range map[string]struct {
		hop  Hop
		want bool
	}{
		"free":                       {Hop{Cards: []models.PriceCard{{}}}, true},
		"a search it does not run":   {Hop{Cards: fee}, true},
		"a search":                   {Hop{Cards: fee, Search: mediabound.Search{Requests: 1}}, false},
		"a search of an own key":     {Hop{Cards: []models.PriceCard{{}}, Search: mediabound.Search{Requests: 1}, SearchUSD: 0.012}, false},
		"a price for each request":   {Hop{Cards: []models.PriceCard{{Request: 0.01}}}, false},
		"a price for its tokens":     {Hop{Cards: []models.PriceCard{{Prompt: 1e-6}}}, false},
		"free, and a file for a fee": {Hop{Cards: []models.PriceCard{{}}, Row: mediabound.ModelRow{NoFiles: true}}, true},
	} {
		cost, _, ok := SureBound(file, tc.hop)
		if tc.hop.free() != tc.want || ok != tc.want {
			t.Errorf("%s: free %v, bound %v; want %v", name, tc.hop.free(), ok, tc.want)
		}
		if tc.hop.Row.NoFiles && cost(100) != 2_200_000 {
			t.Errorf("%s: %d micros, want the fee", name, cost(100))
		}
	}
}

// The pages that were read do not change what a maximum compares: a page can hold
// more text than is usual.
func TestKnownPagesAreStillAGuess(t *testing.T) {
	hop := Hop{Cards: []models.PriceCard{{Prompt: 1e-6}}, Row: mediabound.ModelRow{ID: "a/b"}, Context: 1_000_000}
	bound := func(count func([]byte) (int, bool)) int64 {
		hop.Pages = count
		cost, _, ok := SureBound(requestOf(filePart(onePage(9_000))), hop)
		if !ok {
			t.Fatal("no bound")
		}
		return cost(0)
	}
	if with, without := bound(CountPDFs(&models.BillingState{})), bound(nil); with != without || with != 1_000_000 {
		t.Errorf("%d with the count and %d without, want the whole context", with, without)
	}
}

// The usage of an attempt is counted with its searches, and with the cost that the
// provider reports when that is more.
func TestUsageCostCountsSearches(t *testing.T) {
	reported := 0.5
	hop := Hop{Cards: []models.PriceCard{{Prompt: 1e-6, WebSearch: 0.005}}}
	own := hop
	own.Search = mediabound.Search{Requests: 1}
	for name, tc := range map[string]struct {
		hop   Hop
		usage models.Usage
		want  int64
	}{
		"no search":                {hop, models.Usage{PromptTokens: 1_000}, 1_000},
		"three searches":           {hop, models.Usage{PromptTokens: 1_000, ServerToolUse: &models.ServerToolUsage{WebSearchRequests: 3}}, 16_000},
		"a false number":           {hop, models.Usage{PromptTokens: 1_000, ServerToolUse: &models.ServerToolUsage{WebSearchRequests: -3}}, 1_000},
		"a model that searches":    {own, models.Usage{PromptTokens: 1_000}, 6_000},
		"more searches than usual": {own, models.Usage{PromptTokens: 1_000, ServerToolUse: &models.ServerToolUsage{WebSearchRequests: 3}}, 16_000},
		"a reported cost":          {own, models.Usage{PromptTokens: 1_000, Cost: &reported}, 500_000},
	} {
		if got := tc.hop.UsageCost(&tc.usage); got != tc.want {
			t.Errorf("%s: %d, want %d", name, got, tc.want)
		}
	}
}
