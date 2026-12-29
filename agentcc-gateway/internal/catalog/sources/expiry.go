package sources

import (
	"sort"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/metrics"
)

// PriceCardDaysUntilStaleMetric is the gauge of whole days left before each
// loaded price card goes stale (negative once it is), per provider. It is set
// every time a card is loaded or re-read, so an alert can fire before a card
// silently drops its models from managed routing.
const PriceCardDaysUntilStaleMetric = "agentcc_pricecard_days_until_stale"

// loadedCards remembers the last card each provider loaded and its
// days-until-stale at that load.
var loadedCards = struct {
	sync.Mutex
	cards map[string]*PriceCard
	days  map[string]int
}{cards: map[string]*PriceCard{}, days: map[string]int{}}

// cardClock is the clock a card's first load (at Resolve) is stamped with.
var cardClock = time.Now

// RecordPriceCard sets providerID's expiry gauge from card at now.
func RecordPriceCard(providerID string, card *PriceCard, now time.Time) {
	loadedCards.Lock()
	defer loadedCards.Unlock()
	loadedCards.cards[providerID] = card
	loadedCards.days[providerID] = card.DaysUntilStale(now)
}

// PriceCardExpiries is every loaded card's expiry status at now, sorted by
// provider. The admin catalog reports it so the console can warn before a
// card goes stale.
func PriceCardExpiries(now time.Time) []PriceCardExpiryStatus {
	loadedCards.Lock()
	defer loadedCards.Unlock()
	out := make([]PriceCardExpiryStatus, 0, len(loadedCards.cards))
	for providerID, card := range loadedCards.cards {
		st := card.ExpiryStatus(now)
		st.Provider = providerID
		out = append(out, st)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Provider < out[j].Provider })
	return out
}

// PriceCardExpiryFamilies is the metrics collector for
// PriceCardDaysUntilStaleMetric, one sample per provider with a loaded card.
func PriceCardExpiryFamilies() []metrics.Family {
	loadedCards.Lock()
	defer loadedCards.Unlock()
	fam := metrics.Family{Name: PriceCardDaysUntilStaleMetric, Type: "gauge",
		Help: "Whole days until a provider's price card goes stale (negative once stale), set on every card load"}
	providers := make([]string, 0, len(loadedCards.days))
	for p := range loadedCards.days {
		providers = append(providers, p)
	}
	sort.Strings(providers)
	for _, p := range providers {
		fam.Samples = append(fam.Samples, metrics.Sample{Labels: map[string]string{"provider": p}, Value: float64(loadedCards.days[p])})
	}
	return []metrics.Family{fam}
}

// ForgetPriceCards forgets every loaded card (tests).
func ForgetPriceCards() {
	loadedCards.Lock()
	defer loadedCards.Unlock()
	loadedCards.cards = map[string]*PriceCard{}
	loadedCards.days = map[string]int{}
}
