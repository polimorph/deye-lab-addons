"""Probă de capabilitate, o singură dată per versiune EMHASS: acceptă EMHASS `battery_minimum_state_of_charge` ca parametru de
RULARE (payload MPC)? Din cod: da, prin bucla generică de asocieri (neoficial, nedocumentat); aici se verifică empiric.
Scenariu sintetic: 48 sloturi, consum constant 1 kW, fără PV, import plat scump => bateria se descarcă până la minim/țintă.
A = fără parametrul de rulare (minim din config); B = cu minim 0,25 în payload. Dacă B nu coboară sub 0,25 iar A coboară,
parametrul de rulare e respectat. Scrie data_dir/variants/capabilities.json."""
import asyncio
import json
import logging
import os
import traceback
from importlib.metadata import version

from . import adapter

PROBE_REV = 1
RUNTIME_MIN = 0.25


def _path(data_dir):
    return os.path.join(data_dir, "variants", "capabilities.json")


def needs_run(data_dir):
    try:
        with open(_path(data_dir), encoding="utf-8") as fh:
            d = json.load(fh)
        return d.get("emhass_version") != version("emhass") or d.get("probe_rev") != PROBE_REV or d.get("ok") is not True
    except (OSError, ValueError):
        return True


def synthetic_slots(n=48):
    return [{"ppc_import_price_ron_kwh": 2.0, "ppc_export_price_ron_kwh": 0.5, "pv_actual_kwh": 0.0, "load_kwh": 0.25}
            for _ in range(n)]


async def _run(data_dir):
    rep = {"emhass_version": version("emhass"), "probe_rev": PROBE_REV, "ok": False}
    log = logging.getLogger("lab.variants_probe")
    try:
        emhass_conf, config, params = await adapter.make_context(data_dir, log, name="emhass_data_caps")
        rep["config_soc_min"] = config.get("battery_minimum_state_of_charge")
        slots = synthetic_slots()
        res = {}
        for name, extra in (("A_config_min", None), ("B_runtime_min", {"battery_minimum_state_of_charge": RUNTIME_MIN})):
            runtime, _ = adapter.build_runtime(slots, 0.60, soc_final=0.1, extra=extra)
            df = await adapter.solve(emhass_conf, params, runtime, log)
            res[name] = {"soc_min": round(float(df["SOC_opt"].min()), 4), "soc_end": round(float(df["SOC_opt"].iloc[-1]), 4)}
        rep["results"] = res
        a, b = res["A_config_min"]["soc_min"], res["B_runtime_min"]["soc_min"]
        rep["runtime_soc_min_honored"] = bool(a < RUNTIME_MIN - 0.02 and b >= RUNTIME_MIN - 0.005)
        rep["inconclusive"] = bool(a >= RUNTIME_MIN - 0.02)      # A nu a coborât: scenariul nu discriminează
        rep["ok"] = True
    except Exception as exc:  # noqa: BLE001 — probă: raportăm, nu oprim
        rep["error"] = repr(exc)
        rep["traceback"] = traceback.format_exc()[-3000:]
    os.makedirs(os.path.dirname(_path(data_dir)), exist_ok=True)
    with open(_path(data_dir) + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(rep, fh, indent=1, ensure_ascii=False, default=str)
    os.replace(_path(data_dir) + ".tmp", _path(data_dir))
    return rep


def run(data_dir, timeout=300):
    try:
        return asyncio.run(asyncio.wait_for(_run(data_dir), timeout))
    except asyncio.TimeoutError:
        return {"ok": False, "error": f"timeout {timeout}s"}
