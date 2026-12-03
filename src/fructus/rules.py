"""Rule-based dividend extraction from filing text.

Deterministic and fast: reads every filing. Works sentence by sentence:
  1. keep sentences that talk about a dividend
  2. in each, find per-share amounts (any of USD, GBP pence, EUR, JPY, KRW)
  3. look in that sentence and the next two for ex / record / pay dates, assigning the role by
     the nearest keyword before each date ("payable on", "of record", "ex-dividend")
  4. classify kind (regular, special, interim...) and status (declared, cancelled, forecast...)

It is deliberately conservative. A statement with an amount but no dates and no status verb is
kept as a 'mention' (e.g. "compared with $0.94 last year") and never creates an event on its own.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], start=1)}
MONTHS.update({k[:3]: v for k, v in list(MONTHS.items())})
MONTHS["sept"] = 9

_MON = r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
DATE_PATTERNS = [
    # March 31, 2025 / "October 1 st , 2024" (TotalEnergies' 6-Ks space the suffix and the comma)
    re.compile(_MON + r"\s+(\d{1,2})(?:\s?(?:st|nd|rd|th)\b)?\s?,?\s+(\d{4})", re.I),
    re.compile(r"(\d{1,2})(?:st|nd|rd|th)?\s+" + _MON + r",?\s+(\d{4})", re.I),  # 31 March 2025
    re.compile(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})"),                       # 2025-03-31 / 2025.03.31
]

# amount regexes: (pattern, currency, scale)
_NUM = r"(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?"
AMOUNT_PATTERNS = [
    (re.compile(r"(?:US\s?)?\$\s?" + _NUM), "USD", 1.0),
    (re.compile(_NUM + r"\s?US\s?cents\b", re.I), "USD", 0.01),
    # A bare "cents" means the issuer's own cents: "a dividend of 68 cents per share" from Deutsche Bank is EUR 0.68.
    # None here is filled in by find_amounts with the market's cents currency (USD unless told otherwise).
    (re.compile(_NUM + r"\s?cents\b", re.I), None, 0.01),
    (re.compile(r"£\s?" + _NUM), "GBP", 1.0),
    (re.compile(_NUM + r"\s?(?:pence|p)\b"), "GBP", 0.01),
    (re.compile(r"(?:€|EUR|euro)\s?" + _NUM, re.I), "EUR", 1.0),
    (re.compile(_NUM + r"\s?(?:€|euros?|EUR)\b", re.I), "EUR", 1.0),
    (re.compile(r"(?:¥|JPY)\s?" + _NUM), "JPY", 1.0),
    (re.compile(_NUM + r"\s?yen\b", re.I), "JPY", 1.0),
    (re.compile(r"(?:₩|KRW|Won)\s?" + _NUM), "KRW", 1.0),
    (re.compile(_NUM + r"\s?(?:Korean\s)?(?:won|KRW)\b", re.I), "KRW", 1.0),
]
# What a bare "cents" means, by market. UK issuers in scope (BP, Shell, HSBC) declare in US cents; UK pence are
# read by the "p" / "pence" pattern above. Markets not listed default to USD.
CENTS_CURRENCY = {"DE": "EUR", "FR": "EUR"}
# A dividend amount without the words "per share": "a quarterly cash dividend of $0.21 payable on June 16, 2025 to
# stockholders of record for each of the Company's Class A, Class B, and Class C shares" (Alphabet's earnings 8-Ks,
# 2025-26). Accepted only in exactly that shape, "dividend of <amount> payable", so a total ("dividends of $2.4 billion",
# "dividend payments of $87 were declared") is never read as a per-share amount (D-031).
_IMPLICIT_PER_SHARE_BEFORE = re.compile(r"\bdividend of\s*(?:US\s?)?$", re.I)
_IMPLICIT_PER_SHARE_AFTER = re.compile(r"\s*,?\s*payable\b", re.I)
# ... and a dividend proposed or declared as "a dividend of <amount>": "Board ... proposes annual dividend of EUR 3.56,
# an increase of 6.9%" (Sanofi's results 6-K, Feb 2023: that year's only proposal in its filings, D-032). Totals stay
# out through _BIG ("dividend of EUR 900 million") and the singular "dividend".
_IMPLICIT_PER_SHARE_DECIDED = re.compile(r"\b(?:propos|recommend|declar)\w*\s+(?:an?\s+|the\s+|its\s+)?"
                                         r"(?:annual\s+|ordinary\s+|final\s+|interim\s+|cash\s+)*dividend of\s*(?:US\s?)?$", re.I)
# a figure given only for comparison: "EUR 0.45 per share, up from EUR 0.30 per share for 2022" (Deutsche Bank)
_COMPARISON_BEFORE = re.compile(r"\b(?:up|down)\s+from\s*(?:US\s?)?$"
                                # "has increased by 5 per cent from 3.21 pence per share in 2018" (Lloyds, D-038)
                                r"|\b(?:increas|decreas|ris|fall|fell|grow|grew|rose)\w*\s+(?:by\s+[\d.]+\s*(?:per\s?cent|%)\s+)?from\s*(?:US\s?)?$"
                                # "compared to the dividend of EUR 3.22 per share for the year 2024" (TotalEnergies)
                                r"|\bcompared\s+(?:with|to)\b(?:\s+(?:the|a|an|its|our|last|prior|previous|year's|dividend|of))*\s*(?:US\s?)?$"
                                r"|\b(?:versus|vs\.?)\s*(?:US\s?)?$", re.I)
# dividends already paid, listed as history: "after having paid a dividend of EUR 0.30 per share for 2022 and EUR 0.20
# per share for 2021" (Deutsche Bank)
# ... and "does not include the quarterly cash dividends that have already been paid in fiscal year 2022 (three dividend
# payments each in the amount of KRW 500 per common share ..." (KB)
_PAID_HISTORY_BEFORE = re.compile(r"\b(?:having paid|(?:have|has) already been paid|already paid)\b[^;]{0,130}$", re.I)   # within the sentence: "." would stop at "0.30"
# ... and the part a figure leaves out: "a cash dividend of KRW 2,190 per common share (excluding the quarterly dividend
# amount of KRW 750 per common share that has already been paid)" (KB): the 750 is the interim paid months before
_EXCLUDED_BEFORE = re.compile(r"\bexcluding\s+(?:the\s+)?(?:\w+\s+){0,3}dividends?\s+(?:amounts?\s+)?(?:of\s+)?(?:KRW|Won|EUR|US)?\s*$", re.I)
# a prior year's figure given in brackets for comparison: "The AGM approved the dividend proposal of €2.35 per share for
# fiscal year 2024 (€2.20 per share for fiscal year 2023)", "... €2.50 per share for fiscal year 2025 (fiscal year 2024:
# €2.35 per share)", "a total dividend for 2022 of €2.05 per share (2021: €2.45)" (SAP). Read as news it amended the
# event of the year before and shifted every later year by one (D-038). Only a bracket that names a year, in a sentence
# that has another amount outside the bracket.
_YEAR_BRACKET = re.compile(r"\((?:[^()]{0,40}?\b(?:19|20)\d\d\s*:[^()]{0,40}|[^()]{0,40}?\bfor\s+(?:the\s+)?(?:fiscal\s+)?(?:year\s+)?(?:19|20)\d\d\s*)\)", re.I)
# a part of the dividend, not a payment of its own: "a dividend of €2.45 per share ..., which includes an extraordinary
# dividend component of €0.50 per share to celebrate SAP's 50th anniversary" (inside SAP's FY2021 dividend)
_COMPONENT_BEFORE = re.compile(r"\binclud\w*\s+(?:an?\s+|the\s+)?(?:[\w-]+\s+){0,3}dividends?\s+(?:component\s+|element\s+|portion\s+)?"
                               r"(?:of\s+)?(?:US\s?)?[\$€£¥₩]?\s*$", re.I)
# a year's total, stated next to the payment it sums: "Interim dividend: 40 yen per share ... Full-year dividend (forecast):
# 90 yen per share" (Toyota), "the total annual dividend per share ... is 25 yen" (Sony)
# Not a plain "full year dividend": in UK usage that is the final payment ("Barclays declares a full year dividend of 6.0p
# per share, resulting in a total dividend of 9.0p"); only the forecast total and "total annual" are year totals.
# ("total ordinary dividend ... 3.37 pence" is Lloyds' year total; SAP's single payment is "a total dividend for 2022 of
# €2.05", without "ordinary", and stays a payment)
_YEAR_TOTAL_BEFORE = re.compile(r"\b(?:total\s+annual|annual\s+total|total\s+ordinary)\s+(?:cash\s+)?dividends?\b[^.;]{0,40}?$"
                                r"|\bfull[- ]year\s+dividends?\s*\(?\s*forecast\s*\)?\s*:?\s*$", re.I)
# ... and one already announced, mentioned beside the new one: "This is in addition to the interim ordinary dividend of
# 1.12 pence per share that was announced in the 2019 half year results" (Lloyds' final-dividend announcement)
_ANNOUNCED_AFTER = re.compile(r"^\s*(?:pence\s+|p\s+|cents\s+)?per\s+(?:\w+\s+){0,2}share\s+(?:that|which)\s+(?:was|were|has been)\s+"
                              r"(?:announced|paid|declared)\s+(?:in|on|with)\b", re.I)
_PER_SHARE = re.compile(r"\bper\s+(?:\w+\s+){0,3}(share|ADS|ADR|American Depositary)", re.I)
_BIG = re.compile(r"^\s*(?:million|billion|bn|m\b|trillion)", re.I)

STATUS_RULES = [  # first match wins, most specific first
    # the cancel / suspend verb must sit close to the word dividend ("cancellation of shares" is not news)
    ("cancelled", re.compile(r"(?:\b(cancel\w*|withdr[ae]w\w*|rescind\w*)\b.{0,80}dividend|dividend.{0,80}\b(cancel\w*|withdrawn|rescinded)\b"
                             r"|will not (?:be )?pa(?:y|id).{0,40}dividend|not to pay.{0,40}dividend|decision not to pay)", re.I)),
    ("suspended", re.compile(r"suspen(?:d|sion)\w*.{0,60}dividend|dividend.{0,60}suspen(?:d|sion)", re.I)),
    ("forecast", re.compile(r"\b(forecast|outlook|expects? to (?:pay|declare)|expects? that .{0,80}dividend.{0,60}will be|"
                            r"guidance|plans? to pay|intends? to pay|projected|"
                            # "suggesting a dividend of EUR 1 per share in respect of FY 2025, payable in 2026" (Deutsche Bank)
                            r"suggest\w*)", re.I)),
    # still to be voted: "Subject to approval at the Shareholders' Meeting, the final dividend will be paid ...",
    # "Subject to the Shareholders' decision ..., the final ordinary dividend ... will be EUR 0.79" (TotalEnergies)
    ("proposed", re.compile(r"\bsubject to (?:the )?(?:approval|decision|vote)\w* (?:at|of|by) (?:the |our )?(?:annual general |general )?"
                            r"(?:shareholders|meeting|AGM)|\bsubject to (?:the )?shareholders\W{0,2}s?\W? (?:meeting\W{0,2}s? )?(?:decision|approval|vote)", re.I)),
    # "shareholders approved the proposed dividend of EUR 3.92" (Sanofi) is the approval, not a proposal
    ("approved",re.compile(r"\bapproved\s+(?:the\s+)?(?:proposed|recommended)\b"
                           # "The AGM approved the dividend proposal of €2.50", "the dividend proposal of €2.05 per share for
                           # fiscal year 2022 was approved", "approved all agenda items ..., including the dividend proposal" (SAP)
                           # (a decimal point is not a sentence end: "proposal of €2.20 per share ... was approved")
                           r"|\bapproved\b(?:[^.]|\.\d){0,80}?\bdividend proposal\b"
                           r"|\bdividend proposal\b(?:[^.]|\.\d){0,80}?\b(?:was|were|has been)\s+approved\b", re.I)),
    ("proposed", re.compile(r"\b(propos|recommend)", re.I)),
    ("approved", re.compile(r"\bapprov", re.I)),
    ("declared", re.compile(r"\b(declar|announc|authori[sz]|resolv|determin|set the|board .{0,40} (?:raise|increase)|will pay|to be paid|payable)", re.I)),
]
KIND_RULES = [
    ("special", re.compile(r"\b(special|supplemental|extra(?:ordinary)?|one-time|commemorative|anniversary)\b", re.I)),
    ("variable", re.compile(r"\bvariable\b", re.I)),
    # an explicit final wins over the interims the sentence mentions as context: "considering the first three interim
    # dividends already decided ..., the final ordinary dividend for the fiscal year 2023 will be EUR 0.79", "a dividend of
    # EUR 2.64 ..., i.e. a balance of EUR 0.66 per share to be distributed after deduction of those first three interim
    # dividends" (TotalEnergies). Not "in lieu of a final dividend" (HSBC's fourth interim).
    ("final", re.compile(r"(?<!lieu of a )(?<!instead of a )\bfinal\s+(?:ordinary\s+|(?:19|20)\d\d\s+)?dividend\s+"
                         r"(?:of|for|to be|will|would|at|amounting)\b|\ba balance of\s+(?:€|EUR|\d)", re.I)),
    ("interim", re.compile(r"\binterim\b|\bquarterly dividend for the (?:first|second|third) quarter", re.I)),
    ("final", re.compile(r"\b(final|year-end|year end|fiscal year-end)\b", re.I)),
    ("regular", re.compile(r"\b(quarterly|regular|fixed|base|semi-annual|semiannual|cash dividend)\b", re.I)),
]
# sentences about things that are not ordinary-share cash dividends
NOISE = re.compile(r"prefer(?:ence|red)\s+(?:share|stock)|depositary\s+(?:share|receipt)s?\s*,?\s*(?:each\s+)?represent|"
                   r"\bfee\b|dividend equivalent|dividend reinvestment plan|stock dividend|dividend of .{0,30}shares of|"
                   r"tax credit|withholding|non-cumulative|\bnotes?\b due|coupon|"
                   # preferred-share terms ("may redeem ... the Series D ... $1,000 per share") and spin-offs paid in stock
                   r"\bredeem\w*|\bredemption\b|\bSeries [A-Z]\b|dividend of [\w ]{0,30}common stock", re.I)
# a subsidiary paying its parent: "the board of directors of Kookmin Bank, a wholly-owned subsidiary of KB Financial Group,
# passed a resolution to declare a cash dividend of KRW 2,550" (KB, Shinhan). Also checked against the end of the
# previous fragment when a line break cut the sentence ("... KB Securities, a wholly-owned subsidiary of KB" | "Financial
# Group Inc., passed a resolution to declare an interim cash dividend of KRW 1,004").
SUBSIDIARY_PAYER = re.compile(r"\ba wholly[- ]owned (?:\w+\s+){0,2}subsidiary of\b|\bresolved to pay cash dividends? to\b", re.I)
# ... or named in the sentence before (two fragments back: line breaks cut it), when this one only refers back to it: "... the board of directors of KB Securities
# Co., Ltd. ("KB Securities"), a wholly-owned subsidiary of KB Financial Group, passed a new resolution ... (the "New
# Resolution")" | "The New Resolution declared a cash dividend of KRW 334 per common share"
BACK_REFERENCE = re.compile(r"^\W*(?:The|This|Such)\s+(?:New\s+|Old\s+|said\s+)?(?:resolution|declaration)\b", re.I)
# ... or said in the sentences after it: "As the sole shareholder of Shinhan Bank, the Company is entitled to receive the
# entire amount of the interim dividend", "The entire dividend amount is to be paid to KB Financial Group, which holds all
# of the common shares of Kookmin Bank"
PARENT_RECEIVES = re.compile(r"\bas the sole shareholder of\b|\bwhich holds all of the (?:common )?shares\b", re.I)

# sentences about buybacks / treasury shares / share cancellation: only a direct "cancel ... dividend" counts
SHARE_CANCEL = re.compile(r"cancel\w*\s+(?:of\s+)?(?:\w+\s+){0,3}(?:shares?|stocks?)\b|held in treasury|(?:shares|stock)\b[^.]{0,120}?\bwill be cancel\w*|"
                          r"(?:share|stock)s?\s+(?:\w+\s+){0,3}cancel\w*|scheme shares|treasury (?:share|stock)|buy-?backs?|"
                          r"repurchase|for cancellation|acquisition and/or cancellation", re.I)
# ("share cancellation and dividends" lists two things: the words in between may not include and / or)
DIRECT_DIVIDEND_CANCEL = re.compile(r"cancel\w*\s+(?:the\s+|its\s+|our\s+)?(?:(?!and\b|or\b)[\w-]+\s+){0,5}dividend"
                                    r"|dividends?\b[^.]{0,60}\b(?:was|were|has been|have been|is|be|being)\s+(?:cancel|withdrawn)", re.I)
SCRIP_PROGRAMME = re.compile(r"scrip dividend (?:programme|program|scheme|alternative)|scrip programme|"
                             r"cancel\w*\s+(?:of\s+)?(?:the\s+|its\s+|our\s+)?scrip dividend", re.I)
# Phrases where cancel / suspend applies to shares or a buyback, not to a dividend. They are blanked out before
# the status is classified, so a dividend mentioned in the same sentence (or slide fragment) is not "cancelled":
# "Treasury shares cancellation Cash dividend 0.76" (POSCO slides), "suspension of the share buyback programme
# and rebasing of the dividend" (Shell 2020).
NOT_DIVIDEND_ACTION = re.compile(r"\b(?:treasury\s+)?(?:shares?|stocks?|buy-?backs?)(?:\s+(?:and|&))?\s+cancel\w*"
                                 r"|\bcancel\w*\s+of\s+(?:treasury\s+)?(?:shares|stock)\b"
                                 r"|\bbuy-?backs?\b.{0,30}?(?:and|&)\s+cancel\w*"   # "buyback (KRW 1 tril.) & cancellation"
                                 # modal boilerplate: "the dividend access mechanism may be suspended or terminated at any time"
                                 r"|\b(?:may|could|might)\s+(?:be\s+)?(?:suspend|cancel|terminat|withdr[ae]w)\w*"
                                 r"|\bsuspen\w*\s+of\s+(?:the\s+|its\s+|our\s+)?(?:share\s+)?(?:buy-?back|repurchase)\w*"
                                 r"(?:\s+program(?:me)?)?"
                                 # a hypothetical in bond terms: "if it is decided not to pay out dividends, the interest for
                                 # the above bonds may also not be paid" (Shinhan 2022)
                                 r"|\bif\s+(?:it\s+is\s+)?decided\s+not\s+to\s+pay"
                                 # a depositary moving a date: "Citibank ... has cancelled the ADS Record Date for Shinhan
                                 # Financial Group's FY2023 year-end cash dividends" (the dividend itself was paid)
                                 r"|\bcancel\w*\s+the\s+(?:ADS\s+|ADR\s+)?record\s+date"
                                 # dividends another company pays the issuer: "TotalEnergies and Chevron decide to suspend
                                 # distribution of dividends from gas transport company in Myanmar" (a joint venture's payout)
                                 r"|\bdividends?\s+(?:received\s+)?from\s+(?:the\s+|a\s+|an\s+|its\s+|our\s+|their\s+)?"
                                 r"(?:[\w-]+\s+){0,4}(?:compan(?:y|ies)|subsidiar(?:y|ies)|joint ventures?|affiliates?|associates?)\b", re.I)

# A sentence that only says "dividends of $87 were declared ... representing $15.00 per share" can belong to a
# preferred stock named in the sentence before it (Boeing's mandatory convertible preferred). Unless the
# sentence itself says common / ordinary shares, a preferred-stock subject just before it wins.
PREFERRED_SUBJECT = re.compile(r"prefer(?:ence|red)\s+(?:share|stock)", re.I)
COMMON_SUBJECT = re.compile(r"\b(common|ordinary)\s+(?:share|stock)|\bClass [A-C](?:,? (?:and )?Class [A-C])*,?\s+(?:common\s+)?(?:stock|shares)", re.I)
# Alphabet 2026: "a quarterly cash dividend of $15.63 per share on each of our Series A and Series B mandatory convertible
# preferred stock (... Depositary Shares) and a quarterly cash dividend of $0.22 per share on our Class A, Class B, and Class C
# stock". Such a sentence is read for its common amount only, and the dates are taken from the part of the next sentence
# about the common dividend ("... and the common stock dividend is payable on December 14, 2026 ...").
PREFERRED_TERMS = re.compile(r"prefer(?:ence|red)|\bSeries [A-Z]\b|depositary", re.I)
COMMON_DIVIDEND_CLAUSE = re.compile(r"(?:the\s+)?(?:common|ordinary)\s+(?:stock\s+|share\s+)?dividend|dividend on (?:our )?(?:common|Class)", re.I)
# a declaration paid in instalments: "a dividend of $2.00 per share, payable in two installments of $1.00 per share on
# January 22, 2027 (record date December 16, 2026) and on July 13, 2027 (record date June 11, 2027)" (Disney)
INSTALMENTS = re.compile(r"in (?:two|three|four|\d) install?ments of\s+(?:US\s?)?\$\s?(\d+(?:\.\d+)?) per share", re.I)
INSTALMENT_DATES = re.compile(_MON + r"\s+(\d{1,2}),?\s+(\d{4})\s*\(record date\s+" + _MON + r"\s+(\d{1,2}),?\s+(\d{4})\)", re.I)
# Sentences about a share split or a spin-off distribution carry dates that are not a cash dividend's:
# "effected a four-for-one stock split to shareholders of record as of August 24, 2020". The date
# look-ahead stops at them (AAPL's 2020 10-K turned a raise into a phantom 28 Aug 2020 dividend).
SPLIT_SENTENCE = re.compile(r"\bstock split\b|\bshare split\b|-for-(?:one|\d+)\b|\bsplit\b.{0,40}\beffect", re.I)
# A past raise told as history in an annual or quarterly report: "In April 2020, the Company announced ...
# and raised its quarterly dividend from $0.1925 to $0.205 per share beginning in May 2020". It restates a
# dividend already declared (by the 8-K at the time); without its own dates it is a mention, not a declaration.
PAST_RAISE = re.compile(r"\b(?:raised|increased)\b.{0,60}\bfrom\b.{0,30}\bto\b.{0,40}\b(?:beginning|starting|effective)\b"
                        r"\s+(?:in|with)\b"
                        # the same told the other way round: "Beginning in the first quarter of 2025, we increased our
                        # quarterly cash dividends from $0.50 to $0.525 per share" (META 10-K)
                        r"|\b(?:beginning|starting|effective)\s+(?:in|with)\b.{0,60}\b(?:raised|increased)\b.{0,60}\bfrom\b.{0,30}\bto\b",
                        re.I)

# Korean issuers date a dividend by its record date written as "as of": "announced a quarterly dividend of Won 750 per
# share as of June 30, 2021" (KB). Only right after "per share", and only for KR: elsewhere "as of" is a balance date.
KR_AS_OF = re.compile(r"\bper\s+(?:common\s+)?share\s+as\s+of\s+(?=" + _MON + r")", re.I)

# a reporting period's end: "for the year ended December 31, 2025", "the quarter ending March 31"
_PERIOD_END = re.compile(r"\b(?:years?|quarters?|periods?|months|weeks)\s+end(?:ed|ing)\s*(?:on\s+)?$", re.I)

ROLE_RULES = [
    ("ex_date", re.compile(r"ex[- ]?(?:dividend|date|distribution|rights)", re.I)),
    # "record" as in a record date, not "record revenue for the quarter ended April 26" (NVDA 2026 press release)
    ("record_date", re.compile(r"\brecord\b(?!\s+(?:revenues?|highs?|levels?|quarter\w*|years?|annual|earnings|results|sales|"
                               r"profits?|data|growth|performance|free|cash flow|backlog|orders|margins?))|\bregister(?:ed)?\b|entitlement", re.I)),
    ("pay_date", re.compile(r"\b(payable|paid|payment|pay|distributed|distribution date)\b", re.I)),
]


@dataclass
class Statement:
    kind: str
    status: str
    amount: float
    currency: str
    unit: str
    ex_date: str | None = None
    record_date: str | None = None
    pay_date: str | None = None
    quote: str = ""
    confidence: float = 0.0
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        d = asdict(self)
        d.pop("notes")
        return d


def unwrap(text: str) -> list[str]:
    """Rejoin hard-wrapped lines. Plain-text filings break sentences every ~70 characters, which
    separates "cancel" from "$0.21". Join a line to the next when it doesn't end a sentence and the
    next line continues it (starts lower-case, with a digit or currency) or the line looks wrapped."""
    out: list[str] = []
    last_len = 0  # length of the previous physical line
    for line in (l.strip() for l in text.split("\n")):
        if not line:
            out.append("")
            last_len = 0
            continue
        prev = out[-1] if out else ""
        ends_sentence = bool(re.search(r"[.;:!?|]$", prev))
        continues = bool(re.match(r"[a-z0-9(\$£€¥]|US\$", line))
        looks_wrapped = 45 <= last_len <= 100 and not prev.isupper()
        if prev and not ends_sentence and (continues or looks_wrapped):
            out[-1] = prev + " " + line
        else:
            out.append(line)
        last_len = len(line)
    return out


def split_sentences(text: str) -> list[str]:
    out = []
    for block in unwrap(text):
        block = block.strip()
        if not block:
            continue
        # split on sentence ends, but not inside "U.S." / "Inc." / "No." / decimals
        parts = re.split(r"(?<!\bU\.S)(?<!\bInc)(?<!\bNo)(?<!\bCo)(?<=[.;])\s+(?=[A-Z(])", block)
        out.extend(p.strip() for p in parts if p.strip())
    return out


def _to_iso(m: re.Match, pattern_index: int) -> str | None:
    g = m.groups()

    def month(name: str) -> int:
        return MONTHS[name.lower().rstrip(".")[:3]]

    try:
        if pattern_index == 0:
            mon, d, y = month(g[0]), int(g[1]), int(g[2])
        elif pattern_index == 1:
            d, mon, y = int(g[0]), month(g[1]), int(g[2])
        else:
            y, mon, d = int(g[0]), int(g[1]), int(g[2])
        if not (1990 <= y <= 2100):
            return None
        return date(y, mon, d).isoformat()
    except (KeyError, ValueError):
        return None


def find_dates(s: str) -> list[tuple[int, str]]:
    found = []
    for i, p in enumerate(DATE_PATTERNS):
        for m in p.finditer(s):
            iso = _to_iso(m, i)
            if iso:
                found.append((m.start(), iso))
    found.sort()
    # drop duplicates found by two patterns at the same place
    out, last = [], -10
    for pos, iso in found:
        if pos - last > 3:
            out.append((pos, iso))
        last = pos
    return out


_ANY_AMOUNT = re.compile(r"(?:US\s?)?\$\s?\d|[€£¥₩]\s?\d|\b(?:EUR|JPY|KRW|Won)\s?\d|\d(?:[\d,.]*\d)?\s?(?:yen|cents|pence|euros?|won)\b", re.I)


def _bracket_at(s: str, pos: int) -> re.Match | None:
    """The year-naming bracket that contains position pos, if any."""
    return next((b for b in _YEAR_BRACKET.finditer(s) if b.start() < pos < b.end()), None)


def find_amounts(s: str, cents_currency: str = "USD") -> list[tuple[int, float, str, str]]:
    """(position, amount, currency, unit) for per-share amounts only.

    `cents_currency` is what a bare "cents" means. It is USD for US issuers, and for UK issuers that declare
    in US cents (BP, Shell). It is EUR for euro-area issuers (see CENTS_CURRENCY)."""
    out = []
    taken: list[tuple[int, int]] = []
    for p, ccy, scale in AMOUNT_PATTERNS:
        for m in p.finditer(s):
            if any(a <= m.start() < b for a, b in taken):
                continue
            after = s[m.end(): m.end() + 70]
            if _BIG.match(after):
                continue
            ps = _PER_SHARE.search(after)
            if ps and ps.start() > 45:
                ps = None
            if ps and _ANY_AMOUNT.search(after[: ps.start()]):
                # the "per share" belongs to the nearer figure: "1 Euro 174.7 yen Approx. 175 yen Dividend per Share
                # (Planned)" is an exchange-rate row followed by a header, not a 174.7 yen dividend (Sony, D-038)
                ps = None
            if not ps and not (_IMPLICIT_PER_SHARE_AFTER.match(after)
                               and _IMPLICIT_PER_SHARE_BEFORE.search(s[max(0, m.start() - 45): m.start()])) \
                    and not (_IMPLICIT_PER_SHARE_DECIDED.search(s[max(0, m.start() - 80): m.start()])
                             # not "EUR 3.22/share for fiscal year 2024": TotalEnergies' ANNUAL total of quarterly interims
                             and not after.startswith("/")):
                continue
            bracket = _bracket_at(s, m.start())
            if bracket and any(not (bracket.start() < a.start() < bracket.end()) for a in _ANY_AMOUNT.finditer(s)):
                continue   # a prior year's figure in brackets, beside this year's
            if _ANNOUNCED_AFTER.match(s[m.end(): m.end() + 90]):
                continue   # an earlier dividend, mentioned as already announced or paid
            if _COMPONENT_BEFORE.search(s[max(0, m.start() - 90): m.start()]) \
                    or _YEAR_TOTAL_BEFORE.search(s[max(0, m.start() - 70): m.start()]):
                continue
            if _COMPARISON_BEFORE.search(s[max(0, m.start() - 30): m.start()]) \
                    or _PAID_HISTORY_BEFORE.search(s[max(0, m.start() - 170): m.start()]) \
                    or _EXCLUDED_BEFORE.search(s[max(0, m.start() - 90): m.start()]):
                continue
            if re.match(r"\s*to\s+(?:US\s?)?[\$£€¥₩]?\s?\d", after):
                continue  # "from $1.16 to $1.30 per share": the first figure is the old dividend
            if re.match(r"\s*per\s+(?:\w+\s+){0,3}?share\s+to\s+(?:US\s?)?[\$£€¥₩]\s?\d", after, re.I):
                continue  # "from $0.01 per share to $0.25 per share" (NVDA 2026): the same, with "per share" twice
            before = s[max(0, m.start() - 45): m.start()]
            if re.search(r"\b(?:previous|prior|former)\b[\w ]{0,30}?(?:of\s+)?(?:US\s?)?$", before, re.I):
                continue  # "a 5% increase from the previous quarterly dividend of $0.21" (Alphabet 2026): the old figure
            if re.match(r"\s*per share,?\s+payable in (?:two|three|four|\d) install?ments", after, re.I):
                continue  # the total of a dividend paid in instalments; each instalment is read on its own
            if re.search(r"par value\W*(?:of\s+)?$", before, re.I):
                continue  # "common stock, par value $0.01 per share" (3M's Solventum spin-off read as a $0.01 dividend)
            if re.search(r"(?:\bannual(?:i[sz]ed)? dividend (?:level|rate)|\bexpect\w*[\w -]{0,20}annual dividend)(?: of)?\s*(?:US\s?)?$",
                         before, re.I):
                # "an expected annual dividend level of $1.11 per share" is a year's total, not one payment (AT&T 2022).
                # A plain "annual dividend of EUR 4.12" is kept: annual payers (Sanofi, SAP) declare exactly that.
                continue
            # "$1.30 per share, $5.20 on an annualized basis": the phrase belongs to the NEXT amount, so only
            # look at the text up to where another amount starts (regression found by the forecast backtest)
            rest = after[ps.end(): ps.end() + 40] if ps else after[:40]
            tail = re.split(r"[\$£€¥₩]|\b\d+(?:\.\d+)?\s?(?:cents|pence|p)\b", rest)[0]
            if re.search(r"annuali[sz]ed|annual (?:rate|basis)|per (?:year|annum)|full[- ]year total", tail, re.I):
                continue  # "$2.60 per share on an annualized basis" restates the quarterly amount
            whole, frac = m.group(1), m.group(2)
            value = float(whole.replace(",", "") + ("." + frac if frac else "")) * scale
            if value <= 0 or value > 100000:
                continue
            unit = "per_ads" if ps and ps.group(1).upper() in ("ADS", "ADR", "AMERICAN DEPOSITARY") else "per_share"
            taken.append((m.start(), m.end()))
            out.append((m.start(), round(value, 6), ccy or cents_currency, unit))
    return sorted(out)


def _assign_roles(window: str) -> dict[str, str]:
    roles: dict[str, str] = {}
    for pos, iso in find_dates(window):
        before = window[max(0, pos - 90): pos]
        if _PERIOD_END.search(before[-40:]):
            continue   # "dividends ... paid were $5.32 billion for the year ended December 31, 2025" (META 10-K)
        best, best_pos = None, -1
        for role, rx in ROLE_RULES:
            for m in rx.finditer(before):
                if m.start() > best_pos:
                    best, best_pos = role, m.start()
        if best and best not in roles:
            roles[best] = iso
    return roles


def classify(rules, s: str, default: str) -> str:
    for name, rx in rules:
        if rx.search(s):
            return name
    return default


_D = r"((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4})"
JP_TABLE = re.compile(r"Common\s+[\d,.]+\s+(?:million|billion)\s+yen\s+([\d,]+(?:\.\d+)?)\s+yen\s+" + _D + r"\s+" + _D, re.I)


def extract_jp_tables(text: str, skip: list[tuple[int, int]] | None = None) -> list[Statement]:
    """Japanese earnings reports list dividends in a table: type, total, per share, record date,
    effective (pay) date, and the board meeting that resolved it. Rows under 'Scheduled to be
    resolved' are not yet decided, even though the record date may already have passed."""
    flat = re.sub(r"\s+", " ", text)
    out = []
    for m in JP_TABLE.finditer(flat):
        if any(a <= m.start() < b for a, b in skip or []):
            continue   # a subsidiary's table (see foreign_sections)
        before = flat[max(0, m.start() - 250): m.start()]
        # flattened table headers interleave: "Scheduled to be Type of ... Effective date resolved"
        scheduled = re.search(r"scheduled to be", before, re.I) is not None
        dates = [find_dates(m.group(i)) for i in (2, 3)]
        if not all(dates):
            continue
        record, pay = dates[0][0][1], dates[1][0][1]
        kind = "interim" if record[5:7] in ("09", "06", "12") else "final"
        out.append(Statement(kind=kind, status="proposed" if scheduled else "declared", amount=float(m.group(1).replace(",", "")),
                             currency="JPY", unit="per_share", record_date=record, pay_date=pay,
                             quote=flat[max(0, m.start() - 160): m.end() + 60][:600], confidence=0.9))
    return out


# Japanese results summaries (kessan tanshin) all carry the same table: "2. Dividends | Annual dividends per share |
# First quarter-end | Second quarter-end | Third quarter-end | Year-end | Total" (Sony) or "Annual cash dividends per common
# share | End of first quarter | ... | Year-end | Total" (Toyota), one row per fiscal year: "Fiscal year ended March 31,
# 2024 | - | 40.00 | - | 45.00 | 85.00" / "FY2024 | — | 30.00 | — | 45.00 | 75.00". Only the actual rows are read (a
# "(Forecast)" row is the company's plan, read elsewhere from its sentences). A finished year's row must add up: its
# quarters sum to its Total, which catches a misaligned row before it becomes a dividend. A split year can show no total
# ("- " when the interim is pre-split and the year-end post-split, Sony FY2024): then the row is read only if both the
# interim and the year-end are there. The current year's row is filled left to right as quarters are paid, so a short
# row ("- | 12.50 | -") is that year's interim alone. The record dates are the quarter ends the columns name: for a March
# year-end company, Second quarter-end = 30 September, Year-end = 31 March. (A subsidiary's attached table, "Dividends per
# share | 1Q | 2Q | 3Q | Year-end | Annual" for Hino Motors inside Toyota's 6-K, has other headers and is not read.)
# (the full-year summary in May adds columns between the title and the quarters: "Annual cash dividends per common share
# Total amount of cash dividends (annual) Dividends payout ratio (consolidated) Ratio of ... End of first quarter ... Yen
# Yen Yen Yen Yen Million yen % %"; those titles have no digits, the rows' extra cells are read past the fifth)
JP_ANNUAL_HEADER = re.compile(r"Annual\s+(?:cash\s+)?dividends\s+per\s+(?:common\s+)?share\s+(?:[^\d]{0,320}?\s)?"
                              r"(?:First quarter-end|End of first quarter)"
                              r"\s+(?:Second quarter-end|End of second quarter)\s+(?:Third quarter-end|End of third quarter)"
                              r"\s+Y\s?ear-end\s+Total\s+(?:Yen\s+){5}", re.I)
# (the optional parts after the year never eat the space before the first cell: "FY2024 — 30.00", "... 2025 * - 50.00")
JP_ANNUAL_ROW = re.compile(r"(?:Fiscal year end(?:ed|ing) March 31,\s*|FY\s?)((?:19|20)\d\d)(?P<forecast>\s*\(forecast\))?(?:\s*\*\d?)?"
                           r"(?P<cells>(?:\s+(?:[\d,]+\.\d+|[-—–](?=\s|$)))*)", re.I)


def extract_jp_annual_tables(text: str, skip: list[tuple[int, int]] | None = None) -> list[Statement]:
    flat = re.sub(r"\s+", " ", re.sub(r"[|]", " ", text))
    out = []
    for h in JP_ANNUAL_HEADER.finditer(flat):
        if any(a <= h.start() < b for a, b in skip or []):
            continue
        block = flat[h.end(): h.end() + 700]
        stop = re.search(r"Note|\(Note\)|Revisions to the forecast|\d\.\s+Forecast", block)
        block = block[: stop.start()] if stop else block
        for r in JP_ANNUAL_ROW.finditer(block):
            if r["forecast"]:
                continue
            cells = r["cells"].split()[:5]
            num = [float(c.replace(",", "")) if c[0].isdigit() else None for c in cells]
            fy = int(r.group(1))
            if len(num) == 5:
                quarters, total = num[:4], num[4]
                if total is not None and abs(sum(q for q in quarters if q) - total) > 0.01:
                    continue   # does not add up: misaligned or not this table
                if total is None and not (quarters[1] and quarters[3]):
                    continue   # no total to check against and not both payments: not read
            elif len(num) > 3:
                continue       # four cells: a year-end without its total is ambiguous
            slots = [("interim", f"{fy - 1}-06-30"), ("interim", f"{fy - 1}-09-30"), ("interim", f"{fy - 1}-12-31"), ("final", f"{fy}-03-31")]
            for (kind, record), value in zip(slots, num[:4]):
                if value:
                    out.append(Statement(kind=kind, status="declared", amount=value, currency="JPY", unit="per_share",
                                         record_date=record, quote=flat[h.start(): h.end() + r.end()][:600], confidence=0.85))
    return out


_TD = r"((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4})"
TABLE_HEADER = re.compile(r"^[^\n]*\b(record date|payment date)\b[^\n]*\|[^\n]*\b(record date|payment date)\b[^\n]*dividend[^\n]*$", re.I | re.M)
TABLE_ROW = re.compile(r"^\s*" + _TD + r"\s*\|\s*" + _TD + r"\s*\|\s*\$?\s*\|?\s*(\d+\.\d+)\s*\|", re.M)


def extract_dividend_tables(text: str) -> list[Statement]:
    """Periodic reports that tabulate each dividend: "Record Date | Payment Date | Dividend Per Share | ..." then rows
    "March 14, 2025 | March 26, 2025 | $ | 0.525 | ..." (META's 10-Q and 10-K; its declarations themselves are press
    releases, not filed). Only under a header that names both date columns, in the header's order."""
    out = []
    for h in TABLE_HEADER.finditer(text):
        first_is_record = h.group(1).lower() == "record date"
        block = text[h.end(): h.end() + 3000]
        for m in TABLE_ROW.finditer(block):
            if block[:m.start()].count("\n") > 3 * len(out) + 12:
                break   # past the table
            a, b = find_dates(m.group(1)), find_dates(m.group(2))
            if not (a and b):
                continue
            rec, pay = (a[0][1], b[0][1]) if first_is_record else (b[0][1], a[0][1])
            out.append(Statement(kind="regular", status="declared", amount=float(m.group(3)), currency="USD", unit="per_share",
                                 record_date=rec, pay_date=pay, quote=" ".join(m.group(0).split())[:300], confidence=0.9))
    return out


# TotalEnergies' results tabulate the fiscal year's dividends so far: "Dividend 2021 | First interim | Second interim |
# Third interim | Final | Amount | EUR 0.66 | ... | Set date | ... | Ex-dividend date | ... | Payment date | ...". The
# half-year report carries the whole of the last year once it is paid (the only place the final's dates are filed next to
# its amount); the July and October releases carry the current year's first one or two interims, which is the only
# record of an interim set in April before the scan window opened. One to four columns, always in that order.
_FY_COLUMN = r"\s*\|\s*(First interim|Second interim|Third interim|Final)"
FY_TIMETABLE = re.compile(r"(?:Ordinary\s+)?Dividend\s+((?:19|20)\d\d)(?P<columns>(?:" + _FY_COLUMN + r"){1,4})"
                          r"\s*\|\s*Amount\s*\|(?P<amounts>(?:\s*€\s*\d+\.\d+\s*\|){1,4})", re.I)
_FY_SLOTS = {"first interim": "interim", "second interim": "interim", "third interim": "interim", "final": "final"}
_FY_ORDER = ["first interim", "second interim", "third interim", "final"]


def extract_fy_timetables(text: str) -> list[Statement]:
    flat = re.sub(r"(?:\|\s*)+", "| ", re.sub(r"\s+", " ", text.replace("​", " ")))
    out = []
    for m in FY_TIMETABLE.finditer(flat):
        columns = [c.lower() for c in re.findall(_FY_COLUMN, m["columns"], re.I)]
        amounts = [float(a) for a in re.findall(r"\d+\.\d+", m["amounts"])]
        n = len(columns)
        if columns != _FY_ORDER[:n] or len(amounts) != n:
            continue   # not the company's own column order, or a row short: not this table
        rows: dict[str, list[str]] = {}
        for label, key in (("Ex-dividend date", "ex"), ("Payment date", "pay")):
            at = flat.find(label, m.end(), m.end() + 600)
            ds = find_dates(flat[at + len(label): at + len(label) + 60 * n]) if at >= 0 else []
            rows[key] = [d[1] for d in ds[:n]]
        if len(rows["ex"]) != n or len(rows["pay"]) != n:
            continue   # a table we can't read whole is not read at all
        quote = flat[m.start(): m.end() + 420][:600]
        for slot, amount, ex, pay in zip((_FY_SLOTS[c] for c in columns), amounts, rows["ex"], rows["pay"]):
            out.append(Statement(kind=slot, status="declared", amount=amount, currency="EUR", unit="per_share",
                                 ex_date=ex, pay_date=pay, quote=quote, confidence=0.9))
    return out


# ... and its February results announce the final with its timetable a few lines on: "the final dividend for fiscal year
# 2023 will be 0.79 €/share. Subject to approval at the Shareholders' Meeting, the final dividend will be detached and paid
# in cash, according to the following timetable: | Shareholders | ADS holders | Ex-dividend date | June 19, 2024 | June 18,
# 2024 | Payment date | July 1, 2024 | July 11, 2024". The first date of each row is the shares' (Euronext), not the ADSs'.
FINAL_WILL_BE = re.compile(r"\bfinal\s+(?:ordinary\s+)?dividend\s+for\s+fiscal\s+year\s+(?:19|20)\d\d\s+(?:will|would)\s+be\s+"
                           r"(?:€\s?(\d+\.\d+)|(\d+\.\d+)\s?€)\s?/\s?share", re.I)
FINAL_TIMETABLE = re.compile(r"\bthe\s+final\s+(?:ordinary\s+)?dividend\s+will\s+be\s+(?:detached\s+and\s+)?paid\s+in\s+cash,?\s+"
                             r"according\s+to\s+the\s+following\s+timetable", re.I)


def extract_final_timetable(text: str) -> list[Statement]:
    flat = re.sub(r"(?:\|\s*)+", "| ", re.sub(r"\s+", " ", text.replace("​", " ")))
    out = []
    for m in FINAL_WILL_BE.finditer(flat):
        t = FINAL_TIMETABLE.search(flat, m.end(), m.end() + 1500)
        if not t:
            continue
        dates = {}
        for label, key in (("Ex-dividend date", "ex"), ("Payment date", "pay")):
            at = flat.find(label, t.end(), t.end() + 400)
            ds = find_dates(flat[at + len(label): at + len(label) + 60]) if at >= 0 else []
            dates[key] = ds[0][1] if ds else None
        if not (dates["ex"] and dates["pay"]):
            continue
        out.append(Statement(kind="final", status="proposed", amount=float(m.group(1) or m.group(2)), currency="EUR",
                             unit="per_share", ex_date=dates["ex"], pay_date=dates["pay"],
                             quote=flat[m.start(): t.end() + 160][:600], confidence=0.9))
    return out


# Korean dividend notices filed as a 6-K of their own, set out as a form rather than a sentence (POSCO Holdings, 2023-26):
# "Resolution on Cash Dividend Payment On August 8, 2023 at the Board of Directors meeting, POSCO HOLDINGS INC. resolved to
# pay cash dividend of the 2nd quarter for the fiscal year 2023 as follows: Cash Dividend per Share (KRW) 2,500 Dividend
# Yield (%) 0.6 Record Date June 30, 2023 Provisional Dividend Payment Date August 28, 2023 Total Cash Dividend Amount
# (KRW) 189,690,517,500". The year-end notice says "Resolution on Year-end Dividend Payment ... Year-end Cash Dividends per
# Share (KRW) 2,500 ... Record Date February 29, 2024 Proposed Dividend Payment Date — ..." and then restates the year
# ("Total Annual Dividend per Share (KRW) 10,000 — ... Quarterly Dividend per Share (KRW) 7,500"): those totals are not
# payments, so only the labelled per-share line is read. The sentence extractor finds nothing here: "(KRW) 2,500" has no
# "per share" after the figure.
KR_RESOLUTION = re.compile(
    r"Resolution on (?P<yearend>Year-end )?(?:Cash )?Dividend Payment\s*"
    # a subsidiary's notice, filed by the parent: "(Disclosure of POSCO HOLDINGS' Subsidiary Company POSCO)"
    r"(?P<subsidiary>\((?:Disclosure of )?[^)]{0,80}\bSubsidiary\b[^)]{0,80}\))?\s*"
    r"On\s+" + _TD + r"\s+at the Board of Directors meeting,\s*(?P<payer>[^,]{1,80}?)\s+resolved to pay\s+(?P<what>[^:]{0,160}?)"
    r"\s+as follows:\s*(?:Year-end\s+)?Cash\s+Dividends?\s+per\s+Share\s*\(KRW\)\s*(?P<amount>\d{1,3}(?:,\d{3})+|\d+)", re.I)
KR_RECORD = re.compile(r"Record Date\s+" + _TD, re.I)
KR_PAYMENT = re.compile(r"(?:Provisional|Proposed|Scheduled)?\s*Dividend Payment Date\s+" + _TD, re.I)


def extract_kr_resolutions(text: str) -> list[Statement]:
    """Each notice is one dividend: the board's resolution, the record date and (for quarters) the payment date. The
    payment date of a year-end is often still a dash ("Proposed Dividend Payment Date —"): left empty, not guessed."""
    # the form is a table: its cells arrive as "Cash Dividend per Share (KRW) | 2,500 |", so the cell bars go first
    flat = re.sub(r"\s+", " ", re.sub(r"[|   ]", " ", text))
    out = []
    for m in KR_RESOLUTION.finditer(flat):
        if m["subsidiary"]:
            continue   # the subsidiary's dividend to its parent, not the issuer's to its shareholders (see SUBSIDIARY_PAYER)
        form = flat[m.end(): m.end() + 260]
        rec = KR_RECORD.search(form)
        if not rec:
            continue   # a notice without its record date is not read: the date is what places the dividend
        # the payment date belongs to this notice only if it comes before the next labelled block ("Total ...")
        pay = KR_PAYMENT.search(form, rec.end(), rec.end() + 70)
        record = find_dates(rec.group(1))[0][1]
        payday = find_dates(pay.group(1))[0][1] if pay else None
        kind = "final" if m["yearend"] or re.search(r"\byear-end\b", m["what"], re.I) else "regular"
        out.append(Statement(kind=kind, status="declared", amount=float(m["amount"].replace(",", "")), currency="KRW",
                             unit="per_share", record_date=record, pay_date=payday,
                             quote=flat[m.start(): m.end() + (pay.end() if pay else rec.end())][:600], confidence=0.9))
    return out


# A Japanese parent attaches its listed subsidiaries' results to its own 6-K: "Hino Motors, Ltd. (7205) Financial Results
# for the Fiscal Year Ending March 31, 2025 ... we will not pay a year-end dividend" inside Toyota's (7203) filing. Text
# under another securities code's results header is not about the issuer.
JP_RESULTS_HEADER = re.compile(r"\((\d{4})\)\s*\|?\s*(?:Consolidated\s+)?Financial Results", re.I)


def foreign_sections(text: str, own_code: str | None) -> list[tuple[int, int]]:
    """(start, end) spans of a flattened text that sit under another company's results header."""
    if not own_code:
        return []
    heads = [(m.start(), m.group(1)) for m in JP_RESULTS_HEADER.finditer(text)]
    spans = []
    for (pos, code), nxt in zip(heads, [h[0] for h in heads[1:]] + [len(text)]):
        if code != own_code:
            spans.append((pos, nxt))
    return spans


def extract(text: str, market: str = "US", own_code: str | None = None) -> list[Statement]:
    """`own_code`: the issuer's home-market securities code (Japan), so a subsidiary's attached results are skipped."""
    sents = split_sentences(text)
    flat = " ".join(text.split())
    foreign = foreign_sections(flat, own_code) if market == "JP" else []
    if foreign:
        def at(s: str) -> int:
            return flat.find(" ".join(s.split())[:80])
        sents = [s for s in sents if not any(a <= at(s) < b for a, b in foreign)]
    out: list[Statement] = extract_jp_tables(text, foreign_sections(re.sub(r"\s+", " ", text), own_code)) if market == "JP" else []
    if market == "JP":
        out += extract_jp_annual_tables(text, foreign_sections(re.sub(r"\s+", " ", re.sub(r"[|]", " ", text)), own_code))
    if market == "US":
        out += extract_dividend_tables(text)
    fy_tables = extract_fy_timetables(text) if market == "FR" else []
    if market == "FR":
        out += extract_final_timetable(text)
    if market == "KR":
        out += extract_kr_resolutions(text)
    seen ={(s.kind, s.amount, s.currency, s.pay_date, s.record_date, s.status) for s in out}
    for i, s in enumerate(sents):
        if not re.search(r"dividend|distribution", s, re.I) or len(s) > 1500:
            continue
        cut = sents[i - 1][-160:] if i and re.search(r"\w$", sents[i - 1]) else ""   # a fragment the line break cut off
        if SUBSIDIARY_PAYER.search(s) or SUBSIDIARY_PAYER.search(cut) or any(PARENT_RECEIVES.search(x) for x in sents[i + 1: i + 3]) \
                or (BACK_REFERENCE.search(s) and any(SUBSIDIARY_PAYER.search(x) for x in sents[max(0, i - 2): i])):
            continue
        mixed = False
        if NOISE.search(s):
            cm = COMMON_SUBJECT.search(s)
            # rescued only when every noise match is about preferred stock (not a spin-off paid in shares, a fee, a note...)
            preferred_only = all(PREFERRED_TERMS.search(n.group(0)) for n in NOISE.finditer(s))
            if not (preferred_only and cm and re.search(r"dividend", s[max(0, cm.start() - 160): cm.start()], re.I)):
                continue
            mixed = True   # preferred and common declared together: keep the common part only
        inst = INSTALMENTS.search(s)
        if inst and not mixed:
            status = classify(STATUS_RULES, s, "declared")
            for m in INSTALMENT_DATES.finditer(s, inst.end()):
                ds = find_dates(m.group(0))
                if len(ds) < 2:
                    continue
                st = Statement(kind="regular" if market == "US" else "unknown", status=status if status != "mention" else "declared",
                               amount=float(inst.group(1)), currency="USD", unit="per_share", pay_date=ds[0][1],
                               record_date=ds[1][1], quote=s[:600], confidence=0.9)
                key = (st.kind, st.amount, st.currency, st.pay_date, st.record_date, st.status)
                if key not in seen:
                    seen.add(key)
                    out.append(st)
            continue
        if not COMMON_SUBJECT.search(s) and any(PREFERRED_SUBJECT.search(p) for p in sents[max(0, i - 3): i]):
            continue  # the subject is a preferred stock named just before
        past_raise = bool(PAST_RAISE.search(s))
        amounts = [a for a in find_amounts(s, CENTS_CURRENCY.get(market, "USD")) if a[3] == "per_share"]  # per-ADS amounts restate the same dividend
        if mixed:   # an amount is the common dividend's if no preferred term sits between it and the common subject
            amounts = [a for a in amounts
                       if (cm := COMMON_SUBJECT.search(s, a[0])) and not PREFERRED_TERMS.search(s[a[0]: cm.start()])]
        status = classify(STATUS_RULES, NOT_DIVIDEND_ACTION.sub(" ", s), "mention")
        if status == "cancelled" and (SCRIP_PROGRAMME.search(s) or (SHARE_CANCEL.search(s) and not DIRECT_DIVIDEND_CANCEL.search(s))):
            # ending a scrip programme, or cancelling bought-back shares, is not cancelling a dividend
            status = "mention"
        if status == "mention" and i > 0 and classify(STATUS_RULES[:2], sents[i - 1], "") and amounts:
            # "The Board has cancelled the fourth interim dividend." / "That dividend of $0.21 ... was scheduled ..."
            status = classify(STATUS_RULES[:2], sents[i - 1], "mention")
        if not amounts:
            # status-only statements matter: "the Board has decided to cancel the final dividend"
            if status in ("cancelled", "suspended") and re.search(r"\b(dividend)s?\b", s, re.I) and len(s) < 600:
                key = ("status", status, s[:80])
                if key not in seen:
                    seen.add(key)
                    out.append(Statement(kind=classify(KIND_RULES, s, "unknown"), status=status, amount=None,
                                         currency=None, unit=None, quote=s[:600], confidence=0.5))
            continue
        # look ahead up to three sentences for dates, but stop at one that has its own amount
        follow = []
        # (three, not two: KB puts a history sentence and a tax caveat between the amount and "The record date is ...")
        for nxt in sents[i + 1: i + 4]:
            # ... nor go past a buyback: "Share Repurchase Program | Effective February 7, 2024, the Board ... authorized the
            # Company to repurchase" is not the pay date of Disney's dividend in the sentence before
            if find_amounts(nxt) or len(nxt) > 600 or SPLIT_SENTENCE.search(nxt) or re.search(r"repurchase|buy-?back", nxt, re.I):
                break
            follow.append(nxt)
        if mixed:   # dates: only the part of the following text about the common dividend
            tail = " ".join(follow)
            cm = COMMON_DIVIDEND_CLAUSE.search(tail)
            follow = [tail[cm.start():]] if cm else []
        window = " ".join([s, *follow])
        roles = _assign_roles(window)
        if market == "KR" and "record_date" not in roles and (ao := KR_AS_OF.search(s)):
            ds = find_dates(s[ao.end(): ao.end() + 25])
            if ds and ds[0][0] == 0:
                roles["record_date"] = ds[0][1]
        if past_raise and not _assign_roles(s):
            status, roles = "mention", {}   # history: the dates nearby belong to something else
        multi = len(amounts) > 1
        for pos, amount, ccy, unit in amounts:
            # with several amounts in one sentence, classify the kind from the text nearest each amount
            # ... and when the sentence also mentions a dividend in kind ("this additional extraordinary dividend, exclusively
            # in kind": Sanofi 2022), the cash amount's kind comes from its own neighbourhood, not the in-kind one's words
            clause_end = s.find(",", pos) if s.find(",", pos) > 0 else pos + 60
            ctx = s[max(0, pos - 160): pos + 60] if multi else s[max(0, pos - 60): clause_end] if re.search(r"\bin kind\b", s, re.I) else s
            # a component named after the amount does not set its kind: "a dividend of €2.45 ..., which includes an
            # extraordinary dividend of €0.50" is SAP's regular FY2021 payment with a special inside it (D-038)
            comp = re.search(r",?\s*(?:which\s+)?includ(?:es|ing)\b", s[pos:])
            if comp and not multi:
                ctx = s[: pos + comp.start()]
            kind = classify(KIND_RULES, ctx, "regular" if market == "US" else "unknown")
            amt_status = status
            if status == "forecast":
                # a forecast word that comes only after the next figure is about that figure: "-Interim dividend: 40 yen
                # per share (+10 yen YoY) -Full-year dividend (forecast) : 90 yen per share" (Toyota, D-038)
                nxt = next((a.start() for a in _ANY_AMOUNT.finditer(s) if a.start() > pos + 2), None)
                if nxt is not None:
                    amt_status = classify(STATUS_RULES, NOT_DIVIDEND_ACTION.sub(" ", s[:nxt]), "mention")
            st = Statement(kind=kind, status=amt_status, amount=amount, currency=ccy, unit=unit,
                           quote=s[:600], **({} if multi and len(roles) < 2 else roles))
            n_dates = sum(1 for d in (st.ex_date, st.record_date, st.pay_date) if d)
            st.confidence = round(min(1.0, 0.3 + 0.2 * n_dates + (0.1 if status != "mention" else 0)), 2)
            if status == "mention" and n_dates >= 2 and not past_raise:
                st.status = "declared"   # "payable on X to holders of record Y" is a declaration
            key = (st.kind, st.amount, st.currency, st.pay_date, st.record_date, st.status)
            if key in seen:
                continue
            seen.add(key)
            out.append(st)
    # the fiscal-year table only adds what no sentence said: the Board's own sentence ("the Board of Directors decided to
    # set the second interim dividend ... at 0.66 euro") is the better evidence for the same dividend
    for st in fy_tables:
        key = (st.kind, st.amount, st.currency, st.pay_date, st.record_date, st.status)
        if key not in seen:
            seen.add(key)
            out.append(st)
    return out
