// helpers.jsx builds its fake client with vi.fn; in the browser a plain function does.
export const vi = { fn: (impl) => impl ?? (() => undefined) };
