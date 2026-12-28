/**
 * TradePicker
 *
 * Multi-select for RFI trades, rendered as toggleable chips.
 *
 * Props:
 *   value    – array of selected trade codes, e.g. ["M", "E"]
 *   onChange – (codes: string[]) => void
 *   disabled – optional
 */
import { CheckIcon } from "@heroicons/react/20/solid";
import { TRADE_OPTIONS } from "../constants/trades";

export default function TradePicker({ value = [], onChange, disabled = false }) {
  const selected = Array.isArray(value) ? value : [];

  const toggle = (code) => {
    if (disabled) return;
    onChange(
      selected.includes(code)
        ? selected.filter((c) => c !== code)
        : [...selected, code]
    );
  };

  return (
    <div className="flex flex-wrap gap-2" role="group" aria-label="Trades">
      {TRADE_OPTIONS.map(({ value: code, label }) => {
        const isOn = selected.includes(code);
        return (
          <button
            key={code}
            type="button"
            disabled={disabled}
            aria-pressed={isOn}
            onClick={() => toggle(code)}
            className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-sm font-medium transition-colors disabled:opacity-50 ${
              isOn
                ? "border-indigo-600 bg-indigo-600 text-white"
                : "border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-700 text-gray-700 dark:text-gray-200 hover:bg-gray-50 dark:hover:bg-gray-600"
            }`}
          >
            {isOn && <CheckIcon className="h-4 w-4 shrink-0" />}
            {label}
          </button>
        );
      })}
    </div>
  );
}
