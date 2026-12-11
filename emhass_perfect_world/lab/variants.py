"""Variantele planificatorului pentru decizia B (prețuri contractuale PPC MaxControl), doar în laborator.
Spec: claude/spec_varianta_b_extensie_praguri_lab_2026-12-11.md. Fiecare variantă = un lanț Perfect World separat
(aceeași arhivă, aceeași fizică măsurată, același start), cu prețuri trimise la EMHASS și praguri SOC proprii.
V0 = planificatorul de azi (martor; trebuie să reproducă lanțul principal rând cu rând)."""
import logging
import os
import shutil
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import adapter, contract, perfect, publish, settlement
from .contract import CASH, CONTRACT

DIAG_VERSION = 1
CYCLING_COST = 0.6128          # RON/kWh ciclat (= 1,21 · tarife reglementate); valoarea din spec pentru V2
REGIME_BAND_KWH = 5.0          # banda de histerezis a regimului (spec: „valoare de ales”; NEVERIFICAT, 5 kWh e alegerea mea)
PRIOR = contract.Prior()

# Config EMHASS suprascris DOAR în copia laboratorului. Cheile sunt cele din config-ul de producție (verificat în adapter).
SOC_KEYS = ("battery_soc_deficit_threshold", "battery_soc_surplus_threshold", "battery_minimum_state_of_charge")

VARIANTS = (
    {"id": "v0", "label": "V0 · EMHASS actual (martor)", "import_mode": CASH, "export_mode": CASH, "cycling": 0.0,
     "soc_final": 0.3, "config": {}},
    {"id": "v1", "label": "V1 · prețuri contractuale, fără cost de ciclare", "import_mode": CONTRACT, "export_mode": CONTRACT,
     "cycling": 0.0, "soc_final": 0.3, "config": {}},
    {"id": "v2", "label": "V2 · prețuri cash + cost de ciclare 0,6128", "import_mode": CASH, "export_mode": CASH,
     "cycling": CYCLING_COST, "soc_final": 0.3, "config": {}},
    # soc_final 0 din spec: EMHASS îl ridică la SOC minim (0,10) cu avertisment — efectiv 0,10 (verificat în cod EMHASS 0.18.11)
    {"id": "v3", "label": "V3 · V1 + soc_final 0 (→0,10), prag deficit 0,30, prag surplus 0,90", "import_mode": CONTRACT,
     "export_mode": CONTRACT, "cycling": 0.0, "soc_final": 0.0,
     "config": {"battery_soc_deficit_threshold": 0.30, "battery_soc_surplus_threshold": 0.90}},
    # V3b: ca V3, dar „fără țintă” real la capătul orizontului: soc_final = minim (0,10) și recompensă pozitivă pentru energia
    # rămasă (factor 1,0 × prețul de import din ultimul slot, EMHASS 0.20). Fără recompensă, EMHASS penalizează și depășirea țintei,
    # deci V3 golește bateria la 10 % la capătul fiecărui orizont (care se scurtează spre miezul nopții).
    {"id": "v3b", "label": "V3b · V3 cu soc_final 0,10 și recompensă de capăt 1,0 (fără țintă efectivă)", "import_mode": CONTRACT,
     "export_mode": CONTRACT, "cycling": 0.0, "soc_final": 0.10,
     "config": {"battery_soc_deficit_threshold": 0.30, "battery_soc_surplus_threshold": 0.90,
                "battery_soc_final_reward_factor": 1.0}},
)


def chain_dir(root, vid):
    return os.path.join(root, "variants", vid)


def variant_params(v):
    """Parametrii variantei, exact cum intră în rezultat (trasabilitate)."""
    return {"import_mode": v["import_mode"], "export_mode": v["export_mode"], "cycling_cost_ron_kwh": v["cycling"],
            "soc_final": v["soc_final"], "config": v["config"], "regime_band_kwh": REGIME_BAND_KWH,
            "prior": {"rho": PRIOR.rho, "pi_c": PRIOR.pi_c, "pi_inj": PRIOR.pi_inj, "kwh": PRIOR.kwh}}


def real_slots_before(archive_rows, start_epoch, tz):
    """(epoch, import, export, pe) REALE din luna lui `start_epoch`, înainte de start: sămânța acumulărilor."""
    month = lambda e: datetime.fromtimestamp(e, ZoneInfo(tz)).strftime("%Y-%m")
    m0 = month(start_epoch)
    out = []
    for r in sorted(archive_rows, key=lambda r: r["slot_start_epoch"]):
        e = r["slot_start_epoch"]
        if e >= start_epoch or month(e) != m0:
            continue
        imp, exp, pe = (publish._num(r.get("actual_grid_import_kwh")), publish._num(r.get("actual_grid_export_kwh")),
                        publish._num(r.get("ppc_export_price_ron_kwh")))
        if publish._num(r.get("ppc_import_price_ron_kwh")) > 0:
            out.append((e, imp, exp, pe))
    return out


def make_pricer(v, rules=settlement.DEFAULT_RULES):
    """Funcția `pricer(slots, state) -> (prices, meta)` pentru perfect.advance. V0 întoarce prices=None (cale neschimbată)."""
    def pricer(slots, state):
        est = contract.estimate(state["acct"], PRIOR, REGIME_BAND_KWH)
        meta = {"est_regime": est.regime, "est_rho": round(est.rho, 4), "est_pi_c": round(est.pi_c, 4),
                "est_pi_inj": round(est.pi_inj, 4), "est_balance_kwh": round(est.balance_kwh, 2)}
        if v["import_mode"] == CASH and v["export_mode"] == CASH and not v["cycling"]:
            return None, meta
        prices = contract.plan_prices(slots, est, import_mode=v["import_mode"], export_mode=v["export_mode"],
                                      cycling_cost=v["cycling"], rules=rules)
        return prices, meta
    return pricer


def make_on_slot(loss_kwh, tz):
    def on_slot(state, slot0, row):
        contract.acct_update(state["acct"], slot0["slot_start_epoch"], row["import_kwh"], row["export_kwh"],
                             float(slot0["ppc_export_price_ron_kwh"]), loss_kwh=loss_kwh, tz=tz,
                             prior=PRIOR, band_kwh=REGIME_BAND_KWH)
    return on_slot


async def advance_variant(root, archive, start, tz, emhass_version, v, log=None, max_slots=60, loss_kwh=publish.DEFAULT_LOSS):
    """Un pas pentru o variantă; start = (epoch, soc) al lanțului principal. Întoarce numărul de sloturi procesate."""
    chain = perfect.Chain(chain_dir(root, v["id"]))
    if chain.state is not None and chain.state.get("diag") != DIAG_VERSION:
        shutil.rmtree(chain.dir, ignore_errors=True)       # versiune nouă de logică: reluare curată (doar copia laboratorului)
        chain = perfect.Chain(chain_dir(root, v["id"]))
    if chain.state is None:
        if start is None:
            return 0
        chain.init(*start)
        chain.state["diag"] = DIAG_VERSION
        chain.state["acct"] = contract.new_acct()
        rows = [r for d in archive.days() for r in archive.read_day(d)]
        contract.seed_acct(chain.state["acct"], real_slots_before(rows, start[0], tz), tz=tz, prior=PRIOR, band_kwh=REGIME_BAND_KWH)
        chain.save()
    clog = logging.getLogger("lab.var." + v["id"])
    emhass_conf, config, params = await adapter.make_context(
        root, clog, overrides=v["config"], name="emhass_data_" + v["id"])
    for k, want in v["config"].items():                      # suprascrierea trebuie să ajungă în config
        if float(config.get(k, -1)) != float(want):
            raise RuntimeError(f"{v['id']}: {k}={config.get(k)!r}, așteptat {want}")
    solver = adapter.first_row_solver(emhass_conf, params, clog)
    return await perfect.advance(
        chain, archive, tz, solver, emhass_version, max_slots=max_slots, log=log, soc_final=v["soc_final"],
        pricer=make_pricer(v), on_slot=make_on_slot(loss_kwh, tz),
        row_extra={"config_hash": adapter.config_hash(config), "variant": v["id"]})


def run_variants(root, archive, start, tz, emhass_version, loss_kwh, budget_s=240, chunk=20, log=None):
    """Rulează variantele în rotație, `chunk` sloturi pe variantă, până se termină bugetul de timp sau nu mai e nimic de făcut.
    Bugetul păstrează ciclul principal (captura sloturilor) sub 15 min. O eroare la o variantă nu le oprește pe celelalte."""
    import asyncio
    t0, total = time.time(), 0
    active = list(VARIANTS)
    while active and time.time() - t0 < budget_s:
        for v in list(active):
            if time.time() - t0 >= budget_s:
                break
            try:
                n = asyncio.run(asyncio.wait_for(
                    advance_variant(root, archive, start, tz, emhass_version, v, log=log, max_slots=chunk,
                                    loss_kwh=loss_kwh), 600))
            except Exception as exc:  # noqa: BLE001
                if log:
                    log.warning("variantă %s: %r", v["id"], exc)
                active.remove(v)
                continue
            total += n
            if n < chunk:
                active.remove(v)          # prins din urmă (sau așteaptă orizont): nu o mai încercăm în acest ciclu
    if total and log:
        log.info("variante: %d sloturi în %.0f s", total, time.time() - t0)
    return total


def _month_of(epoch, tz):
    return datetime.fromtimestamp(epoch, ZoneInfo(tz)).strftime("%Y-%m")


def summarize_variants(main_rows, variants, archive_by_epoch, loss_kwh, emhass_version, tz="Europe/Bucharest"):
    """Variante vs STOCK / REAL / V0, pe ACELEAȘI sloturi scorate (intersecția tuturor). `variants`: listă (meta, rânduri).
    Criteriul spec: B trece doar dacă bate sau egalează STOCK, nu doar REAL. Sensibilitate: fără sloturile cu salt de contor."""
    def ok(rows):
        return {r["slot_start_epoch"] for r in rows if not r.get("skipped") and r.get("scored")}
    common = None
    for _, rows in variants:
        common = ok(rows) if common is None else common & ok(rows)
    if not common:
        return None
    pick = lambda rows, es=common: [r for r in rows if r["slot_start_epoch"] in es]
    per = {}
    for meta, rows in variants:
        s = publish.summarize(pick(rows), archive_by_epoch, loss_kwh, emhass_version)
        if s is None:
            return None
        per[meta["id"]] = s
    ref = per[variants[0][0]["id"]]                          # lumile REAL și STOCK sunt aceleași în toate (aceleași sloturi)
    stock, real = ref["worlds"]["STOCK_PPC"], ref["worlds"]["REAL"]
    v0 = per.get("v0", ref)["worlds"]["PERFECT"]
    out = {}
    for meta, _ in variants:
        w = per[meta["id"]]["worlds"]["PERFECT"]
        d = {"label": meta["label"], "params": variant_params(meta), **{k: w[k] for k in w}}
        d["settle_delta_vs_stock_ron"] = round(w["settle_value_ron"] - stock["settle_value_ron"], 3) + 0.0
        d["settle_delta_vs_real_ron"] = round(w["settle_value_ron"] - real["settle_value_ron"], 3) + 0.0
        d["settle_delta_vs_v0_ron"] = round(w["settle_value_ron"] - v0["settle_value_ron"], 3) + 0.0
        d["settle_delta_vs_stock_inv_at_import_ron"] = round(
            w["settle_value_inv_at_import_ron"] - stock["settle_value_inv_at_import_ron"], 3) + 0.0
        # fără sloturile cu salt de contor, fără inventar (cost de decontare brut, mai mic = mai bine)
        d["settle_exanom_delta_cost_vs_stock_ron"] = round(stock["settle_exanom_cost_ron"] - w["settle_exanom_cost_ron"], 3) + 0.0
        d["passes_vs_stock"] = d["settle_delta_vs_stock_ron"] >= 0 and d["settle_exanom_delta_cost_vs_stock_ron"] >= 0
        out[meta["id"]] = d
    by_month = {}
    for m in sorted({_month_of(e, tz) for e in common}):
        es = {e for e in common if _month_of(e, tz) == m}
        row = {}
        for meta, rows in variants:
            s = publish.summarize(pick(rows, es), archive_by_epoch, loss_kwh, emhass_version)
            if s:
                row[meta["id"]] = round(s["worlds"]["PERFECT"]["settle_cost_ron"], 3)
                row["stock"] = round(s["worlds"]["STOCK_PPC"]["settle_cost_ron"], 3)
                row["real"] = round(s["worlds"]["REAL"]["settle_cost_ron"], 3)
                row["slots"] = s["slots_counted"]
                row["regime"] = s["worlds"]["STOCK_PPC"]["settle_regime"]
        by_month[m] = row
    return {
        "emhass_version": emhass_version, "slots_counted": ref["slots_counted"],
        "excluded_counter_anomaly_slots": ref["excluded_counter_anomaly_slots"],
        "from_slot_epoch": ref["from_slot_epoch"], "through_slot_epoch": ref["through_slot_epoch"],
        "physics": ref["physics"], "loss_kwh_per_slot": loss_kwh,
        "stock_ppc": stock, "real": real, "variants": out, "by_month_settle_cost_ron": by_month,
        "v0_parity": parity(main_rows, dict(variants_rows(variants)).get("v0", []), common),
        "method": "LAB_VARIANT_B_SAME_PERIOD_PERFECT_WORLD",
    }


def variants_rows(variants):
    return [(m["id"], rows) for m, rows in variants]


def parity(main_rows, v0_rows, common=None, tol=1e-6):
    """V0 trebuie să reproducă lanțul principal (aceleași prețuri, aceeași config, același start)."""
    a = {r["slot_start_epoch"]: r for r in main_rows if not r.get("skipped")}
    b = {r["slot_start_epoch"]: r for r in v0_rows if not r.get("skipped")}
    es = sorted(set(a) & set(b))
    bad = [e for e in es if abs(a[e]["import_kwh"] - b[e]["import_kwh"]) > tol or abs(a[e]["export_kwh"] - b[e]["export_kwh"]) > tol]
    return {"slots": len(es), "mismatch": len(bad), "first_mismatch_epoch": bad[0] if bad else None}


def flatten(s):
    """Atribute compacte pentru senzor; detaliul complet e în summary.json."""
    a = {k: s[k] for k in ("emhass_version", "slots_counted", "excluded_counter_anomaly_slots", "from_slot_epoch",
                           "through_slot_epoch", "physics", "loss_kwh_per_slot", "method", "v0_parity")}
    a["by_month_settle_cost_ron"] = s["by_month_settle_cost_ron"]
    for vid, d in s["variants"].items():
        for k in ("settle_cost_ron", "settle_exanom_cost_ron", "settle_value_ron", "settle_delta_vs_stock_ron",
                  "settle_delta_vs_real_ron", "settle_delta_vs_v0_ron", "passes_vs_stock", "import_kwh", "export_kwh", "soc_end_pct"):
            a[f"{vid}_{k}"] = d.get(k)
    a["stock_settle_cost_ron"] = s["stock_ppc"].get("settle_cost_ron")
    a["real_settle_cost_ron"] = s["real"].get("settle_cost_ron")
    a["variant_ids"] = list(s["variants"])
    return a
