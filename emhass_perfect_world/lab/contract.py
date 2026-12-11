"""Prețuri marginale sub decontarea lunară PPC MaxControl, pentru planificator (funcții pure, fără I/O).

Decontarea (settlement.py) e neliniară: π̄_c și π̄_inj sunt medii ponderate pe luna întreagă. Planificatorul vede însă un
singur slot, deci are nevoie de derivata costului lunar în raport cu energia acelui slot. Cu C = import brut al lunii,
P = livrare, ρ = P/C, π_t = π_c(t) (cu plafon și componentă fixă), R = tarife reglementate, k = 1 + TVA:

  DEFICIT (C > P), cost = k·[(C−P)·π̄_c + R·C],  π̄_c = Σ C_t·π_t / C
      import slot t :  k·[(1−ρ)·π_t + ρ·π̄_c + R]     (mai plat decât π_t + R: ρ din consum se compensează la π̄_c)
      export slot t :  k·π̄_c                          (PLAT: nu depinde de slot)
  SURPLUS (P > C), cost = k·R·C − (P−C)·π̄_inj,  π̄_inj = Σ P_t·max(pe_t,0) / P
      import slot t :  k·R + π̄_inj                    (plat)
      export slot t :  σ·π̄_inj + (1−σ)·pe_t,  σ = C/P (→ prețul slotului când C ≪ P)

Formulele sunt verificate în teste prin derivata numerică a `settlement.settle_slots`.
Ce NU știe planificatorul la momentul slotului: C, P, π̄_c, π̄_inj FINALE ale lunii. Ele se estimează din ce s-a acumulat
până atunci (`acct`), netezit cu un a-priori de `Prior.kwh` kWh pseudo-observații, ca să nu explodeze la începutul lunii."""
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from .settlement import DEFAULT_RULES, consumption_price

DEFICIT, SURPLUS = "DEFICIT", "SURPLUS"
CASH, CONTRACT = "CASH", "CONTRACT"


@dataclass(frozen=True)
class Prior:
    """A-priori al lunii (înainte de prima energie acumulată). Valorile sunt estimări din iarna 2026, NU măsurători
    confirmate: contor PPC noiembrie P/C = 0,58 (verdict 01.12); π̄_c ≈ 1,02 (verdict 01.12, 4.B); π̄_inj nemăsurat în
    regim surplus (iarna nu are surplus), valoare orientativă."""
    rho: float = 0.6        # P/C
    pi_c: float = 1.02      # RON/kWh, fără TVA, cu componenta fixă
    pi_inj: float = 0.9     # RON/kWh, fără TVA
    kwh: float = 30.0       # greutatea a-priori-ului, în kWh de consum pseudo-observat


@dataclass(frozen=True)
class Estimate:
    regime: str
    rho: float              # P/C estimat, limitat la [0, 1] pentru formulele de deficit
    pi_c: float
    pi_inj: float
    sigma: float            # C/P estimat, limitat la [0, 1] pentru formulele de surplus
    balance_kwh: float      # P − C estimat (cu a-priori)


def new_acct(regime=DEFICIT):
    return {"month": None, "c": 0.0, "p": 0.0, "wc": 0.0, "wp": 0.0, "regime": regime}


def estimate(acct, prior=Prior(), band_kwh=5.0):
    """Estimarea lunii în curs din acumulări + a-priori. Regimul are histerezis pe soldul P−C (bandă ± `band_kwh`):
    iarna 2026 regimul era la limită deficit/surplus, iar fără bandă prețurile marginale ar sări între două formule."""
    c = acct["c"] + prior.kwh
    p = acct["p"] + prior.kwh * prior.rho
    pi_c = (acct["wc"] + prior.kwh * prior.pi_c) / c
    pi_inj = (acct["wp"] + prior.kwh * prior.rho * prior.pi_inj) / p if p > 0 else prior.pi_inj
    balance = p - c
    regime = acct.get("regime", DEFICIT)
    if regime == DEFICIT and balance > band_kwh:
        regime = SURPLUS
    elif regime == SURPLUS and balance < -band_kwh:
        regime = DEFICIT
    return Estimate(regime, min(max(p / c, 0.0), 1.0), pi_c, pi_inj, min(max(c / p, 0.0), 1.0) if p > 0 else 1.0, balance)


def acct_update(acct, epoch, import_kwh, export_kwh, pe, *, rules=DEFAULT_RULES, loss_kwh=0.0, tz="Europe/Bucharest",
                prior=Prior(), band_kwh=5.0):
    """Acumulează un slot realizat în luna lui calendaristică locală (la schimbarea lunii acumulările se reiau de la zero;
    regimul rămâne ca memorie a histerezisului). `loss_kwh` = pierderea fixă a invertorului, import suplimentar în contor."""
    month = datetime.fromtimestamp(epoch, ZoneInfo(tz)).strftime("%Y-%m")
    if acct.get("month") != month:
        acct.update(month=month, c=0.0, p=0.0, wc=0.0, wp=0.0)
    imp = import_kwh + loss_kwh
    acct["c"] += imp
    acct["p"] += export_kwh
    acct["wc"] += imp * consumption_price(pe, rules)
    acct["wp"] += export_kwh * max(pe, 0.0)
    acct["regime"] = estimate(acct, prior, band_kwh).regime
    return acct


def import_price(pe, est, rules=DEFAULT_RULES):
    """Preț marginal de import pentru slotul cu prețul de export (PZU−TG, min 0) `pe`, cu TVA. RON/kWh."""
    k = 1.0 + rules.vat
    if est.regime == DEFICIT:
        return k * ((1.0 - est.rho) * consumption_price(pe, rules) + est.rho * est.pi_c + rules.regulated)
    return k * rules.regulated + est.pi_inj


def export_price(pe, est, rules=DEFAULT_RULES):
    """Preț marginal de export (valoare încasată/evitată pe kWh livrat). RON/kWh."""
    if est.regime == DEFICIT:
        return (1.0 + rules.vat) * est.pi_c
    return est.sigma * est.pi_inj + (1.0 - est.sigma) * max(pe, 0.0)


def plan_prices(slots, est, *, import_mode=CASH, export_mode=CASH, cycling_cost=0.0, cycling_split=0.5, rules=DEFAULT_RULES):
    """Prețurile unui orizont, pentru `adapter.build_runtime(prices=...)`: listă de (import, export, adj_import, adj_export).
    CASH = prețurile din arhivă (planificatorul de producție de azi); CONTRACT = prețuri marginale de mai sus, cu estimarea
    `est` constantă pe tot orizontul. `import`/`export` sunt prețurile de bază (export-ul decide curtailment-ul economic,
    deci rămâne neatins de costul de ciclare); `cycling_cost` (RON/kWh ciclat) se împarte: `cycling_split` din el se scade din
    exportul trimis la EMHASS, restul se adaugă la import, astfel că o buclă rețea→baterie→rețea plătește exact `cycling_cost`
    iar exportul direct de PV pierde doar partea lui."""
    out = []
    for r in slots:
        pe = float(r["ppc_export_price_ron_kwh"])
        imp = float(r["ppc_import_price_ron_kwh"]) if import_mode == CASH else import_price(pe, est, rules)
        exp = pe if export_mode == CASH else export_price(pe, est, rules)
        out.append((imp, exp, cycling_cost * (1.0 - cycling_split), -cycling_cost * cycling_split))
    return out


def seed_acct(acct, slots, **kw):
    """Inițializează luna în curs din istoric (la pornirea unui lanț la mijlocul lunii). slots: (epoch, import_kwh,
    export_kwh, pe) REALE, în ordine; pierderea fixă e deja în contorul real, deci loss_kwh=0."""
    for epoch, imp, exp, pe in slots:
        acct_update(acct, epoch, imp, exp, pe, loss_kwh=0.0, **kw)
    return acct
