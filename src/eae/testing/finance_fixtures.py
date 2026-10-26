"""Synthetic three-statement models for the stage 5 financial rules (TEST FILES).

Every stored value is computed here in plain Python, independently of the engine's evaluator, in the same operation
order as the formula that stores it. ``three_statement(defects=False)`` is a clean, balanced model whose only check
is effective. ``three_statement(defects=True)`` plants one defect of each kind (README in fixtures/synthetic).
"""
from __future__ import annotations

from .fixtures import formula_workbook

YEARS = [2024, 2025, 2026, 2027]
COLS = ["B", "C", "D", "E"]
COST, AR_PCT, AP_PCT, PAYOUT = 0.6, 0.2, 0.1, 0.25
REVENUE = [1000, 1100, 1210, 1331]


def _status(ok: bool) -> str:
    return "OK" if ok else "Error"


def three_statement(defects: bool = False) -> bytes:
    inputs = {"A1": "Cost ratio", "B1": COST, "A2": "Receivables % of revenue", "B2": AR_PCT,
              "A3": "Payables % of costs", "B3": AP_PCT, "A4": "Dividend payout", "B4": PAYOUT}
    title = "TEST FILE - synthetic model" + (" with planted defects" if defects else "")
    IS: dict[str, object] = {"A1": title, "A2": "Income statement (USD)"}
    BS: dict[str, object] = {"A1": "Balance sheet (USD)"}
    CF: dict[str, object] = {"A1": "Cash flow (USD)"}
    SC: dict[str, object] = {"A1": "Receivables schedule (USD)"}
    CK: dict[str, object] = {"A1": "Checks"}
    SU: dict[str, object] = {"A1": "Summary (USD 000)"}
    IS["A3"] = "Year"
    for sh, hr in ((BS, 2), (CF, 2), (CK, 2), (SU, 2)):
        sh[f"A{hr}"] = "Year"
    for c, y in zip(COLS, YEARS):
        IS[f"{c}3"] = y
        for sh in (BS, CF, CK, SU):
            sh[f"{c}2"] = y
    for c, y in zip(COLS[1:], YEARS[1:]):
        SC[f"{c}2"] = y
    SC["A2"] = "Year"
    IS.update({"A4": "Revenue", "A5": "Costs", "A6": "Net income"})
    BS.update({"A3": "Cash", "A4": "Accounts receivable", "A5": "Total assets", "A6": "Accounts payable",
               "A7": "Total liabilities", "A8": "Share capital", "A9": "Retained earnings", "A10": "Total equity",
               "A11": "Total liabilities and equity"})
    CF.update({"A3": "Net income", "A4": "(Increase) in receivables", "A5": "Increase in payables",
               "A6": "Dividends paid", "A7": "Net change in cash", "A8": "Opening cash", "A9": "Closing cash"})
    SC.update({"A3": "Opening accounts receivable", "A4": "Increase in receivables", "A5": "Closing accounts receivable"})
    SU["A3"] = "Cash"

    rev, cost, ni = [], [], []
    cash, ar, ap, sc_, re_, ta, tl, te, tle = ([] for _ in range(9))
    cf: dict[str, list] = {k: [] for k in ("ni", "dar", "dap", "div", "chg", "open", "close")}
    for t, c in enumerate(COLS):
        r = float(REVENUE[t])
        k = -COST * r
        n = r + k
        IS[f"{c}4"] = REVENUE[t]
        IS[f"{c}5"] = (f"=-Inputs!$B$1*{c}4", k)
        IS[f"{c}6"] = (f"={c}4+{c}5", n)
        rev.append(r), cost.append(k), ni.append(n)
        p = COLS[t - 1] if t else None
        if t == 0:
            a_r, a_p, s_c, r_e, cl = 200.0, 100.0, 300.0, 100.0, 300.0
            BS.update({f"{c}4": 200, f"{c}6": 100, f"{c}9": 100})
            CF[f"{c}9"] = 300
            cf["close"].append(cl)
        else:
            a_r = r * AR_PCT
            a_p = -k * AP_PCT
            BS[f"{c}4"] = (f"=IS!{c}4*Inputs!$B$2", a_r)
            BS[f"{c}6"] = (f"=-IS!{c}5*Inputs!$B$3", a_p)
            d_ar = ar[t - 1] - a_r
            d_ap = a_p - ap[t - 1]
            div = -n * PAYOUT
            chg = ((n + d_ar) + d_ap) + div
            op = cf["close"][t - 1]
            cl = op + chg
            CF[f"{c}3"] = (f"=IS!{c}6", n)
            CF[f"{c}4"] = (f"=BS!{p}4-BS!{c}4", d_ar)
            CF[f"{c}5"] = (f"=BS!{c}6-BS!{p}6", d_ap)
            CF[f"{c}6"] = (f"=-IS!{c}6*Inputs!$B$4", div)
            CF[f"{c}7"] = (f"=SUM({c}3:{c}6)", chg)
            CF[f"{c}8"] = (f"={p}9", op)
            CF[f"{c}9"] = (f"={c}8+{c}7", cl)
            cf["close"].append(cl)
            r_e = (re_[t - 1] + n) + div
            BS[f"{c}9"] = (f"={p}9+IS!{c}6+CF!{c}6", r_e)
            s_c = 300.0
        if defects and c == "E":
            s_c = 350.0                                    # unbalanced: share capital typed 350 in one year only
        BS[f"{c}8"] = int(s_c)
        csh = cl
        BS[f"{c}3"] = (f"=CF!{c}9", csh)
        cash.append(csh), ar.append(a_r), ap.append(a_p), sc_.append(s_c), re_.append(r_e)
        ta.append(csh + a_r), tl.append(a_p), te.append(s_c + r_e), tle.append(a_p + (s_c + r_e))
        BS[f"{c}5"] = (f"={c}3+{c}4", ta[t])
        BS[f"{c}7"] = (f"={c}6", tl[t])
        BS[f"{c}10"] = (f"={c}8+{c}9", te[t])
        BS[f"{c}11"] = (f"={c}7+{c}10", tle[t])
        # summary in thousands: the defect omits the /1000
        SU[f"{c}3"] = (f"=BS!{c}3", csh) if defects and c == "D" else (f"=BS!{c}3/1000", csh / 1000)
        # checks -------------------------------------------------------------------------------------------------
        CK["A3"] = "Balance check"
        CK[f"{c}3"] = (f"=IF(ROUND(BS!{c}5-BS!{c}11,2)=0,\"OK\",\"Error\")", _status(round(ta[t] - tle[t], 2) == 0))
        if t:
            SC[f"{c}3"] = (f"=BS!{p}4", ar[t - 1])
            SC[f"{c}5"] = (f"=BS!{c}4", a_r)
            SC[f"{c}4"] = (f"={c}5-{c}3", a_r - ar[t - 1])
    if defects:
        SC["D3"] = 0                                       # opening receivables typed as zero
        SC["D4"] = ("=D5-D3", ar[2] - 0)
        CK["A4"] = "Assets check"                          # compares total assets with its own components
        CK["A5"] = "Cash check"                            # compares balance-sheet cash with the cell it copies
        CK["A6"] = "Balance check (rounded)"               # tolerance far wider than the amounts compared
        CK["A7"] = "Debt covenant check"                   # status typed by hand
        for t, c in enumerate(COLS):
            CK[f"{c}4"] = (f"=BS!{c}5-(BS!{c}3+BS!{c}4)", ta[t] - (cash[t] + ar[t]))
            CK[f"{c}5"] = (f"=IF(BS!{c}3=CF!{c}9,\"OK\",\"Error\")", "OK")
            CK[f"{c}6"] = (f"=IF(ABS(BS!{c}5-BS!{c}11)<1000,\"OK\",\"Error\")", _status(abs(ta[t] - tle[t]) < 1000))
            CK[f"{c}7"] = "OK"
    return formula_workbook({"Inputs": inputs, "IS": IS, "BS": BS, "CF": CF, "Schedules": SC, "Checks": CK,
                             "Summary": SU})
