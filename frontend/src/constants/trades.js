/**
 * Shared trade (discipline) definitions.
 *
 * RFIs carry one or more trade codes. The backend stores them in `trades`
 * (a list of codes) and keeps the legacy single `trade` in sync with the
 * first entry.
 */

export const TRADE_OPTIONS = [
  { value: "M", label: "Mechanical" },
  { value: "E", label: "Electrical" },
  { value: "C", label: "Civil" },
  { value: "S", label: "Structural" },
  { value: "P", label: "Architectural" },
];

export const TRADE_LABELS = TRADE_OPTIONS.reduce((acc, o) => {
  acc[o.value] = o.label;
  return acc;
}, {});

/** Label for a single code, falling back to the raw code. */
export const tradeLabel = (code) => TRADE_LABELS[code] || code || "";

/**
 * Human-readable, comma-separated labels for a list of codes.
 * Accepts the `trades` array, or falls back to a single `trade` code.
 */
export function tradesLabel(trades, fallbackTrade) {
  const codes = Array.isArray(trades) && trades.length
    ? trades
    : (fallbackTrade ? [fallbackTrade] : []);
  if (!codes.length) return "—";
  return codes.map(tradeLabel).join(", ");
}
