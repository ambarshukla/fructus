# Build log

## 2026-11-21: first build (one session)

- EDGAR access checked: `data.sec.gov` and `/Archives` answer a generic client name, and
  `www.sec.gov/files` needs a contact. The client reads `SEC_USER_AGENT` from `.env`.
- All 27 CIKs checked against EDGAR company names before use.
- 6-K volume measured: HSBC furnishes ~300 a year, mostly buyback notices. UK filers title their 6-Ks,
  so a title skip-list removes the noise. Japanese, Korean, German and French filers use generic
  titles, so those are full-text screened inside narrow windows.
- Ollama benchmark on one press release: qwen2.5-coder 7b took 52 s and mislabelled a US
  quarterly dividend as "interim". The 3b model took 27 s. Decision D-003 (rules first).
- First resolve on US data: COST and NVDA timelines correct, including the NVDA 2024 10-for-1
  split showing as $0.04 → $0.01. META had one event only: later declarations are absent from its
  8-Ks. Added 10-Q / 10-K scanning (D-009) and a coverage-gap check.
- HSBC 2020 cancellation found in the filings ("in response to a request from the Bank of England
  through the UK's Prudential Regulation Authority..."). Four extractor bugs fixed from that data:
  ADR-fee "cancellation" false positive, a cancellation applied to all open events (D-007),
  preference/ADS amounts (D-008), undated cancellation not linked.
- Point-in-time replay bugs found by testing HSBC on 1 Feb / 1 Mar / 1 May 2020: an undated
  declaration attached to the wrong event (now must match on amount), and later filings citing a
  cancelled dividend revived it (cancellation is now sticky).
- Plain-text 6-Ks are hard-wrapped at ~70 characters, splitting "cancelled" from "$0.21". Added
  line unwrapping, after which the 1 April 2020 HSBC statement extracts correctly on its own filing date.
- XBRL reconciliation caught a parser error on Costco: "...from 57 to 65 cents per share, or $2.60
  per share on an annualized basis" had produced a $2.60 dividend. Annualised amounts are now skipped;
  recon is special-aware (Costco's tag excludes specials).
- First LLM review item (Shell, Mar 2020): the LLM correctly called "The Board expects that the first
  quarter 2020 interim dividend will be $0.47" a forecast, and correctly ignored "cancelling the Scrip
  Dividend Programme". The rules were right that "on the register at" is a record date (the LLM said ex-date).
  Both lessons went into the rules, with tests. The LLM also hung on one document: output is now capped.
- Japan: Toyota's resolution table parsed. The FY2026 year-end (¥50, record date 31 Mar 2026) is still
  "scheduled to be resolved" on 13 May 2026. Korea: KB's 6-Ks describe the record-date reform in two
  steps (annual first, quarterly after the 21 Jan 2025 law change), which corrected markets.yaml.
- KB pairs dividends with "cancellation of treasury shares": share cancellations are now excluded.
- Payment calendar (year x month per company) and a cross-company month calendar. The calendar
  immediately showed a false "cancelled" on HSBC's Sep 2025 dividend: Hang Seng Bank's privatisation
  text. Fixed in the rules and by D-014. Years outside the scan windows are now labelled "not scanned".
- Source viewer (D-013): highlighted passage, full extracted text, original document in a sandbox.

## 2026-11-22
- Explorer is now the home page: companies searchable and grouped by country on the left; the selected
  company's dividend history on the right (mini chart, newest first by year, announced → ex → record →
  paid, a source link on every dividend, every filing that touched it on expand). URL keeps the selection.
- The mini chart breaks its line over gaps longer than ~13 months: a flat line through unscanned years
  would claim the dividend was unchanged.
- Resolver: a dated statement older than 120 days at filing can now confirm an existing event (not
  create one). Toyota's FY2025 ¥50 was stuck at "proposed" because its confirmation came a year later.
