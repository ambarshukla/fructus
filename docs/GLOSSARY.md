# Glossary

- **ADS / ADR**: American Depositary Share / Receipt. A US-traded certificate representing a fixed
  number of a foreign company's shares (e.g. 1 HSBC ADS = 5 ordinary shares).
- **AGM**: Annual General Meeting. Shareholders vote on final dividends in the UK, Germany, France and Japan.
- **Declaration date**: when the board formally declares the dividend. Becomes public via a filing.
- **Ex-date (ex-dividend date)**: first trading day on which a buyer does *not* get the dividend.
  Set relative to the record date by the settlement cycle.
- **Record date**: date on which you must be on the register to receive the dividend.
- **Pay date**: when cash (or scrip shares) is delivered.
- **T+1 / T+2**: settlement cycle, in business days after the trade. Under T+1 (US since 28 May 2024)
  the ex-date equals the record date. Under T+2 it is one business day earlier.
- **Interim / final**: UK, European and Japanese terms. Interims are declared by the board, and the
  final is usually approved at the AGM.
- **Special dividend**: a one-off payment outside the regular schedule.
- **Variable dividend**: a payment that changes each period with a formula (e.g. a share of free cash flow).
- **Scrip dividend**: new shares instead of cash, at the holder's election.
- **Kessan tanshin**: Japanese summary earnings report. Includes the company's own dividend forecast.
- **6-K / 8-K / 10-Q / 10-K / 20-F**: SEC forms. 8-K = current report (US). 6-K = foreign private
  issuer report. 10-Q / 10-K = US quarterly / annual reports. 20-F = foreign annual report.
- **XBRL**: machine-readable tagging in financial filings. `CommonStockDividendsPerShareDeclared`
  is the US GAAP concept used for reconciliation.
- **Point-in-time**: evaluating as of a past date using only what was known then. Avoids look-ahead leakage.
- **Grounding**: checking that an LLM's claimed source text actually exists in the document.
- **PRA**: Prudential Regulation Authority, the UK bank regulator. In March 2020 it asked large UK
  banks to cancel dividends.
- **CIK**: Central Index Key, SEC's permanent id for a filer. fructus keys issuers on it (tickers change).
- **FIGI**: Financial Instrument Global Identifier, an open standard (OpenFIGI). Identifies an instrument
  at three levels: listing (one trading venue), composite (every venue in one country) and share class
  (the same share in every country). An ADR and the ordinary share behind it are different instruments
  with different FIGIs at every level, share class included (D-026).
- **Knowledge time vs business time**: when the market could know a fact (the EDGAR acceptance
  timestamp of the filing that states it) vs when the thing it describes happens (ex / record / pay).
- **Statement**: one dividend fact read from one source by one extractor version.
- **Event**: one dividend, with a permanent id assigned when it is first seen.
- **Version**: a statement linked to an event. An event's state is the fold of its versions in knowledge-time order.
- **Match window**: how far apart two statements' dates may be and still describe the same dividend,
  derived from the issuer's cadence (about a third of the gap between its dividends).
- **Closed event**: a dividend whose pay date passed more than a week before a new statement appeared.
  A disagreeing statement about it goes to review instead of changing it.
- **Superseded**: a statement read by an older extractor version that has since read the filing again.
  Kept, not deleted.
- **In force**: a statement that is neither superseded nor retracted. Only these shape an event.
- **Carried**: a re-read statement identical to the one it replaces, linked to the same event.
- **Retracted**: a link withdrawn by a reviewer's later decision (a `retracted` version, not a deletion).
- **Withdrawn**: an event with no statement in force any more (e.g. its only reading was a rule error).
  Kept with its id and history; not shown.
- **Review item**: a question for a person. *Extraction*: the rules and the LLM read a filing differently.
  *Match*: the matcher is not confident which dividend a statement belongs to.
- **Run**: one execution of a pipeline step. Derived rows (checks, backtests, risk scores) carry its id.
- **Append-only**: rows are added, never deleted and re-inserted. Enforced in production by roles
  without DELETE or TRUNCATE.
