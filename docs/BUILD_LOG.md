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
