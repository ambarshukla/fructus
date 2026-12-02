// Shared helpers for all pages.
const $ = (sel, root = document) => root.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const api = (path) => fetch(path).then((r) => { if (!r.ok) throw new Error(r.status); return r.json(); });

// "6-K" + its title, without repeating the form: many titles are just "FORM 6-K" or "6-K"
function formLabel(form, title) {
  const t = (title || "").trim(), bare = t.toUpperCase().replace(/^FORM\s+/, "");
  return !t || bare === (form || "").toUpperCase() ? (form || "") : `${form} · ${t}`;
}

// A company's filings are scanned only inside its configured windows (some were chosen for one story, e.g. the
// 2020 dividend cuts). When the last window closed more than a year ago, "nothing since" is a fact about our scope,
// not about the company: pages say what was scanned instead.
function scanScope(windows) {
  if (!windows || !windows.length) return null;
  const end = windows.map((w) => String(w[1])).sort().pop(), start = windows.map((w) => String(w[0])).sort()[0];
  const ym = (s) => new Date(s + "T00:00:00Z").toLocaleDateString(undefined, { month: "short", year: "numeric", timeZone: "UTC" });
  const closed = (Date.now() - new Date(end + "T00:00:00Z")) / 864e5 > 365;
  return { start, end, closed, label: `${ym(start)} – ${ym(end)}` };
}

const CCY = { USD: "$", GBP: "£", EUR: "€", JPY: "¥", KRW: "₩" };
function money(amount, ccy) {
  if (amount == null) return "—";
  const sym = CCY[ccy] ?? (ccy ? ccy + " " : "");
  const digits = ccy === "JPY" || ccy === "KRW" ? (amount % 1 ? 2 : 0) : (amount < 0.1 ? 4 : amount < 1 ? 3 : 2);
  return sym + amount.toLocaleString(undefined, { minimumFractionDigits: Math.min(digits, 2), maximumFractionDigits: digits });
}
const KIND_COLOR = { special: "var(--series-2)", variable: "var(--series-3)" };
const kindColor = (k) => KIND_COLOR[k] ?? "var(--series-1)";
// "unknown" is the extractor's word for "the filing doesn't say regular, interim or final" (common outside the US);
// on a page it reads as a defect, so it is shown as plain "dividend", as the overview already does
const kindLabel = (k) => (k === "unknown" ? "dividend" : k);
const MARKET_NAME = { US: "United States", UK: "United Kingdom", DE: "Germany", FR: "France", JP: "Japan", KR: "South Korea" };

function nav(active) {
  const links = [["/", "Explorer"], ["/forecasts", "Forecasts"], ["/calendar", "Calendar"], ["/overview", "Overview"], ["/markets", "Markets"], ["/review", "Review queue"], ["/docs", "API"]];
  return `<header class="top"><a class="brand" href="/">fructus<span>dividend lifecycles from primary filings</span></a>
    <nav>${links.map(([h, t]) => `<a href="${h}" class="${h === active ? "on" : ""}">${t}</a>`).join("")}</nav></header>`;
}
const FOOTER = `<footer>Independent personal project. Built from public SEC EDGAR filings (8-K, 10-Q, 10-K, 6-K) and
  issuers' XBRL data; no proprietary data. Extraction is automated and can be wrong: every number links to the filing it came from.
  Forecasts are naive baselines for illustration, not investment advice.</footer>`;
