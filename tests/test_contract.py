import asyncio, os, sys, tempfile, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "emhass_perfect_world"))
sys.path.insert(0, os.path.dirname(__file__))
from lab import adapter, contract, perfect, settlement, variants  # noqa: E402
from lab.contract import CASH, CONTRACT, DEFICIT, SURPLUS  # noqa: E402
from test_perfect import FakeSolver, TZ, epoch, make_archive  # noqa: E402

R = settlement.DEFAULT_RULES
K = 1 + R.vat


def month(scale_p):
    """O lună sintetică de 96 de sloturi cu prețuri variabile; scale_p scalează livrarea (deficit <1, surplus >1)."""
    out = []
    for i in range(96):
        pe = 0.2 + 0.9 * ((i * 7) % 24) / 24            # 0,2 .. 1,1 (depășește plafonul 0,999 în unele sloturi)
        out.append((epoch("2026-11-10") + 900 * i, 0.30 + 0.05 * (i % 5), scale_p * 0.20 * (1 + (i % 3)), pe))
    return out


def totals_to_est(slots, regime):
    acct = contract.new_acct(regime)
    for e, imp, exp, pe in slots:
        contract.acct_update(acct, e, imp, exp, pe, tz=TZ)
    # fără a-priori: estimare exactă din acumulări (prior.kwh=0 → greutate 0)
    return contract.estimate(acct, contract.Prior(kwh=0.0), band_kwh=0.0)


class Marginals(unittest.TestCase):
    """Prețurile marginale = derivata numerică a costului lunar din settlement.settle_slots."""

    def cost(self, slots, extra=None):
        s = [(imp, exp, pe) for _, imp, exp, pe in slots] + (extra or [])
        return settlement.settle_slots(s, R)["cost_ron"]

    def marginal(self, slots, pe, d_imp=0.0, d_exp=0.0, h=1e-4):
        base = self.cost(slots)
        return (self.cost(slots, [(d_imp * h, d_exp * h, pe)]) - base) / h

    def test_deficit(self):
        slots = month(0.6)
        est = totals_to_est(slots, DEFICIT)
        self.assertEqual(est.regime, DEFICIT)
        for pe in (0.25, 0.7, 1.4):
            self.assertAlmostEqual(contract.import_price(pe, est), self.marginal(slots, pe, d_imp=1), places=3)
            self.assertAlmostEqual(contract.export_price(pe, est), -self.marginal(slots, pe, d_exp=1), places=3)

    def test_surplus(self):
        slots = month(3.0)
        est = totals_to_est(slots, SURPLUS)
        self.assertEqual(est.regime, SURPLUS)
        for pe in (0.25, 0.7, 1.4):
            self.assertAlmostEqual(contract.import_price(pe, est), self.marginal(slots, pe, d_imp=1), places=3)
            self.assertAlmostEqual(contract.export_price(pe, est), -self.marginal(slots, pe, d_exp=1), places=3)

    def test_deficit_export_is_flat_and_import_flatter_than_spot(self):
        est = totals_to_est(month(0.6), DEFICIT)
        self.assertEqual(contract.export_price(0.1, est), contract.export_price(0.9, est))
        spread_contract = contract.import_price(0.9, est) - contract.import_price(0.1, est)
        self.assertAlmostEqual(spread_contract, (1 - est.rho) * K * 0.8, places=6)
        self.assertLess(spread_contract, K * 0.8)


class Estimator(unittest.TestCase):
    def test_month_rollover_resets_totals_keeps_regime(self):
        acct = contract.new_acct()
        contract.acct_update(acct, epoch("2026-11-30", 23, 45), 1.0, 0.0, 0.5, tz=TZ)
        self.assertEqual((acct["month"], acct["c"]), ("2026-11", 1.0))
        contract.acct_update(acct, epoch("2026-12-01", 0, 0), 2.0, 0.5, 0.5, tz=TZ)
        self.assertEqual((acct["month"], acct["c"], acct["p"]), ("2026-12", 2.0, 0.5))

    def test_loss_counts_as_import(self):
        acct = contract.new_acct()
        contract.acct_update(acct, epoch("2026-11-10"), 0.0, 0.0, 0.5, loss_kwh=0.0295, tz=TZ)
        self.assertAlmostEqual(acct["c"], 0.0295)

    def test_prior_dominates_at_month_start_then_fades(self):
        acct = contract.new_acct()
        e0 = contract.estimate(acct)
        self.assertAlmostEqual(e0.rho, contract.Prior().rho)
        for i in range(2000):                               # ~ 500 kWh de consum cu rho≈0.2
            contract.acct_update(acct, epoch("2026-11-10") + 900 * i, 0.25, 0.05, 0.6, tz=TZ)
        self.assertLess(contract.estimate(acct).rho, 0.25)

    def test_regime_hysteresis(self):
        acct = contract.new_acct(DEFICIT)
        acct.update(month="2026-11", c=100.0, p=100.0 + 5.0)            # sold +5 kWh
        est = contract.estimate(acct, contract.Prior(kwh=0.0), band_kwh=10.0)
        self.assertEqual(est.regime, DEFICIT)                           # +5 < banda 10: rămâne deficit
        acct["p"] = 100.0 + 15.0
        self.assertEqual(contract.estimate(acct, contract.Prior(kwh=0.0), band_kwh=10.0).regime, SURPLUS)
        acct["regime"] = SURPLUS; acct["p"] = 100.0 - 5.0                # −5 > −10: rămâne surplus
        self.assertEqual(contract.estimate(acct, contract.Prior(kwh=0.0), band_kwh=10.0).regime, SURPLUS)

    def test_seed_uses_only_same_month_before_start(self):
        rows = [{"slot_start_epoch": epoch("2026-10-31", 12), "actual_grid_import_kwh": 9, "actual_grid_export_kwh": 0,
                 "ppc_import_price_ron_kwh": 1.5, "ppc_export_price_ron_kwh": 0.5},
                {"slot_start_epoch": epoch("2026-11-02", 12), "actual_grid_import_kwh": 1, "actual_grid_export_kwh": 0.5,
                 "ppc_import_price_ron_kwh": 1.5, "ppc_export_price_ron_kwh": 0.5},
                {"slot_start_epoch": epoch("2026-11-05", 12), "actual_grid_import_kwh": 7, "actual_grid_export_kwh": 0,
                 "ppc_import_price_ron_kwh": 1.5, "ppc_export_price_ron_kwh": 0.5}]
        sl = variants.real_slots_before(rows, epoch("2026-11-04", 15), TZ)
        self.assertEqual([s[0] for s in sl], [epoch("2026-11-02", 12)])


class Prices(unittest.TestCase):
    SLOTS = [{"ppc_import_price_ron_kwh": 1.9, "ppc_export_price_ron_kwh": 0.8, "pv_actual_kwh": 0.1, "load_kwh": 0.2},
             {"ppc_import_price_ron_kwh": 1.2, "ppc_export_price_ron_kwh": 0.01, "pv_actual_kwh": 0.1, "load_kwh": 0.2}]

    def test_cash_equals_archive_and_default_runtime(self):
        est = contract.estimate(contract.new_acct())
        pr = contract.plan_prices(self.SLOTS, est)
        self.assertEqual([(a, b) for a, b, _, _ in pr], [(1.9, 0.8), (1.2, 0.01)])
        rt_default, _ = adapter.build_runtime(self.SLOTS, 0.5)
        rt_cash, _ = adapter.build_runtime(self.SLOTS, 0.5, prices=pr)
        self.assertEqual(rt_default, rt_cash)                   # V0 / cash fără ciclare: payload identic cu cel de până acum

    def test_curtailment_follows_effective_export(self):
        est = contract.estimate(contract.new_acct())            # deficit
        pr = contract.plan_prices(self.SLOTS, est, import_mode=CONTRACT, export_mode=CONTRACT)
        rt, latch = adapter.build_runtime(self.SLOTS, 0.5, prices=pr)
        self.assertFalse(latch)
        self.assertGreater(rt["prod_price_forecast"][1], 0.5)    # export contractual în deficit nu intră în curtailment la pe=0,01
        rt0, _ = adapter.build_runtime(self.SLOTS, 0.5)
        self.assertEqual(rt0["prod_price_forecast"][1], adapter.CURTAIL_TIEBREAK)

    def test_cycling_split(self):
        est = contract.estimate(contract.new_acct())
        pr = contract.plan_prices(self.SLOTS, est, cycling_cost=0.6, cycling_split=0.5)
        rt, _ = adapter.build_runtime(self.SLOTS, 0.5, prices=pr)
        self.assertAlmostEqual(rt["load_cost_forecast"][0], 1.9 + 0.3)
        self.assertAlmostEqual(rt["prod_price_forecast"][0], 0.8 - 0.3)
        self.assertEqual(rt["prod_price_forecast"][1], adapter.CURTAIL_TIEBREAK)   # în curtailment nu se atinge

    def test_extra_runtime_overrides(self):
        rt, _ = adapter.build_runtime(self.SLOTS, 0.5, extra={"battery_minimum_state_of_charge": 0.2})
        self.assertEqual(rt["battery_minimum_state_of_charge"], 0.2)


class Chains(unittest.TestCase):
    def run_v(self, d, ar, v, n=8):
        chain = perfect.Chain(os.path.join(d, v["id"]))
        chain.init(epoch("2026-11-05", 12), 0.40)
        chain.state["acct"] = contract.new_acct()
        solver = FakeSolver()
        done = asyncio.run(perfect.advance(
            chain, ar, TZ, solver, "0.18.8", max_slots=n, pricer=variants.make_pricer(v),
            on_slot=variants.make_on_slot(0.0295, TZ), soc_final=v["soc_final"]))
        return chain, solver, done

    def test_v0_is_parity_with_plain_chain(self):
        with tempfile.TemporaryDirectory() as d:
            ar = make_archive(d, ["2026-11-05", "2026-11-06"])
            plain = perfect.Chain(os.path.join(d, "plain")); plain.init(epoch("2026-11-05", 12), 0.40)
            sp = FakeSolver()
            asyncio.run(perfect.advance(plain, ar, TZ, sp, "0.18.8", max_slots=8))
            v0, sv, n = self.run_v(d, ar, variants.VARIANTS[0])
            self.assertEqual(n, 8)
            self.assertEqual(sp.calls, sv.calls)                # payload-uri identice, slot cu slot
            rows_p, rows_v = plain.read_slots("2026-11-05"), v0.read_slots("2026-11-05")
            self.assertEqual(variants.parity(rows_p, rows_v)["mismatch"], 0)
            self.assertIn("est_regime", rows_v[0])
            self.assertNotIn("sent_import_price", rows_v[0])

    def test_v1_sends_contract_prices_and_updates_account(self):
        with tempfile.TemporaryDirectory() as d:
            ar = make_archive(d, ["2026-11-05", "2026-11-06"])
            ch, solver, n = self.run_v(d, ar, variants.VARIANTS[1])
            r0 = ch.read_slots("2026-11-05")[0]
            self.assertNotAlmostEqual(solver.calls[0]["load_cost_forecast"][0], 1.9)
            self.assertAlmostEqual(r0["sent_import_price"], solver.calls[0]["load_cost_forecast"][0])
            self.assertGreater(ch.state["acct"]["c"], 0)       # realizările acumulate pentru slotul următor
            self.assertEqual(ch.state["acct"]["month"], "2026-11")

    def test_v3_config_and_soc_final(self):
        v3 = variants.VARIANTS[3]
        self.assertEqual(v3["config"], {"battery_soc_deficit_threshold": 0.30, "battery_soc_surplus_threshold": 0.90})
        self.assertEqual(v3["soc_final"], 0.0)
        self.assertEqual([v["id"] for v in variants.VARIANTS], ["v0", "v1", "v2", "v3", "v3b"])
        v3b = variants.VARIANTS[4]
        self.assertEqual(v3b["soc_final"], 0.10)
        self.assertEqual(v3b["config"]["battery_soc_final_reward_factor"], 1.0)


class Summary(unittest.TestCase):
    def test_summarize_variants_smoke(self):
        with tempfile.TemporaryDirectory() as d:
            ar = make_archive(d, ["2026-11-05", "2026-11-06"])
            by_epoch = {r["slot_start_epoch"]: r for day in ar.days() for r in ar.read_day(day)}
            vr = []
            for v in variants.VARIANTS:
                ch, _, _ = Chains().run_v(d, ar, v)
                vr.append((v, ch.read_slots("2026-11-05")))
            main = vr[0][1]
            s = variants.summarize_variants(main, vr, by_epoch, 0.0295, "0.18.8", TZ)
            self.assertIsNotNone(s)
            self.assertEqual(s["slots_counted"], 8)
            self.assertEqual(s["v0_parity"]["mismatch"], 0)
            self.assertAlmostEqual(s["variants"]["v0"]["settle_delta_vs_v0_ron"], 0.0)
            self.assertEqual(set(s["variants"]), {"v0", "v1", "v2", "v3", "v3b"})
            self.assertIn("2026-11", s["by_month_settle_cost_ron"])
            a = variants.flatten(s)
            self.assertIn("v3_settle_delta_vs_stock_ron", a)


if __name__ == "__main__":
    unittest.main()
