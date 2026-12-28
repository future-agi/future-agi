package batch

import "time"

const UnstoredLimit = unstoredLimit

type testClock struct {
	now   func() time.Time
	ticks <-chan time.Time
}

func (c testClock) Now() time.Time                                     { return c.now() }
func (c testClock) NewTicker(time.Duration) (<-chan time.Time, func()) { return c.ticks, func() {} }

// WithTestClock gives the owner of a batch its time, and a renewal for each of ticks.
func WithTestClock(now func() time.Time, ticks <-chan time.Time) Option {
	return func(p *Processor) { p.clock = testClock{now, ticks} }
}
