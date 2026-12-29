package mediabound

// Search is what a model does that searches the web by itself. Every other model
// needs a search tool for it, which a call on credits cannot send.
type Search struct {
	Requests int  // each one costs the model's price for a web search
	Guessed  bool // the model can run more than Requests
	// WholeContext is set when nobody publishes how much of what the model reads
	// counts as its prompt.
	WholeContext bool
	// ListedUSD is the dearest price for one search in the two bundled price lists,
	// for a price card that has none.
	ListedUSD float64
}

// searches is by the exact name. The makers publish no number of searches for a
// call, December 2026: one is assumed, and 50 for deep research, which is a guess
// like the 50 pages of a file without a known size.
var searches = map[string]Search{
	"perplexity/sonar":               {Requests: 1, ListedUSD: 0.012},
	"perplexity/sonar-pro":           {Requests: 1, ListedUSD: 0.014},
	"perplexity/sonar-pro-search":    {Requests: 1, ListedUSD: 0.018},
	"perplexity/sonar-reasoning":     {Requests: 1, ListedUSD: 0.014},
	"perplexity/sonar-reasoning-pro": {Requests: 1, ListedUSD: 0.014},
	"perplexity/sonar-deep-research": {Requests: 50, Guessed: true, WholeContext: true, ListedUSD: 0.005},
}

// SearchOf is the search of the model with this id, the zero Search for a model
// that does none by itself.
func SearchOf(id string) Search { return searches[exactName(id)] }
