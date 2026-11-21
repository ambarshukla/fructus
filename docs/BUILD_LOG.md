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
