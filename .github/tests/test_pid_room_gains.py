"""Room-specific proof, retained gain selection, and guarded PID phase transitions."""
import importlib
from pathlib import Path
import runpy
import unittest

ROOT = Path(__file__).resolve().parents[2]
f = runpy.run_path(str(ROOT / ".github/tests/test_pid_room_observation.py"))
Runtime, SPEC, MODEL = (f[k] for k in ("Runtime", "SPEC", "MODEL"))
base = f["f"]
prod = f["runtime_module"]
gains = importlib.import_module(f["pkg"] + ".pid_room_gains")
store = importlib.import_module(f["pkg"] + ".pid_adaptive_store")
methods = ("_pid_room_profile", "_pid_room_phase", "_pid_apply_room_profile")
base["fixture"]["fixture"]["fixture"]["base"]["extract"](
    ROOT / "custom_components/environment_manager/equipment_runtime.py", methods, prod.__dict__)


class ProfileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        f["RoomComparisonTests"].setUp(self)
        r = self.runtime
        for method in methods:
            setattr(r, method, getattr(prod, method).__get__(r))
        r._schedule_pid_review_notice = lambda *_: None

    def change(self, name, state, *, age=900):
        f["RoomComparisonTests"].changed(self, f[name], state, age=age)

    def proof(self):
        r = self.runtime
        sample = r.sample()
        observer = r.evidence()
        r._pid_adaptive_samples[SPEC.identifier] = sample
        cfg = gains.proof_settings(r.cfg, sample)
        proposal = store.proposal_for(cfg, observer.snapshot(), sample["context"], r.now)
        assert proposal is not None, observer.snapshot()
        r.record["pid_passive_review"] = proposal
        return {**r.proof(approved_id=proposal["id"]), "room_scope": sample["room_scope"]}

    async def test_real_reviews_store_both_conditions_without_overwriting_baseline(self):
        r = self.runtime
        closed = self.proof()
        self.assertTrue(await r.async_review_pid(SPEC, "approve", closed["approved_id"], operating_mode="heat"))
        self.assertEqual(r.sample()["room_requested"], closed["apply"])
        self.assertEqual(r.cfg["kp"], closed["current"]["kp"])
        self.assertEqual(r.config_commits, [])
        self.change("DOOR", "on")
        opened = self.proof()
        self.assertNotEqual(opened["context"], closed["context"])
        self.assertTrue(await r._pid_adaptive_apply(SPEC, opened))
        self.assertEqual(len(r.record[gains.STORE_KEY]), 2)
        r.now += 60
        self.change("DOOR", "off")
        self.assertEqual(r.sample()["room_requested"], closed["apply"])
        self.assertEqual(r.config_commits, [])
        self.assertEqual(r.calls, [])

    async def test_contact_race_stale_feedback_and_opt_out_cannot_authorize(self):
        r = self.runtime
        proof = self.proof()
        self.change("DOOR", "on", age=10)
        self.assertIsNone(r.sample().get("room_scope"))
        self.assertFalse(await r._pid_adaptive_apply(SPEC, proof))
        self.change("DOOR", "off", age=800)
        self.assertNotEqual(r.sample()["room_scope"]["continuity"], proof["room_scope"]["continuity"])
        self.assertFalse(await r._pid_adaptive_apply(SPEC, proof))
        self.change("WINDOW", "on")
        self.assertFalse(r.sample()["safe"])
        self.assertNotIn(gains.STORE_KEY, r.record)

    async def test_binary_off_transfer_preserves_phase_and_active_gains(self):
        r = self.runtime
        proof = self.proof()
        self.assertTrue(await r._pid_adaptive_apply(SPEC, proof))
        sample = r.sample()
        self.assertNotEqual(sample["room_requested"], sample["gains"])
        kw = dict(metric=sample["metric"], goal=sample["target"], increasing=sample["increasing"],
                  profile="home", mode=sample["native_mode"], on_min=120., off_min=120.)
        old = proof["current"]
        cfg = {**r.cfg, "preset": r.cfg.get("preset") or "home"}
        signature = (kw["metric"], kw["goal"], kw["increasing"], kw["profile"], kw["mode"], cfg["preset"],
                     old["kp"], old["ki"], old["kd"], cfg["cycle_seconds"], kw["on_min"], kw["off_min"])
        memory = MODEL.pid_step(19., sample["target"], r.now-60, increasing=sample["increasing"],
                                **old, sample=cfg["sample_seconds"])
        cap = MODEL.capabilities(r.manager, SPEC)
        native = r.hass.states.get(cap.primary)
        anchor = r.now-500.
        picked, sig, new_memory, new_anchor = r._pid_room_phase(
            SPEC, cfg, sample, native, signature, memory, anchor, **kw)
        self.assertEqual(picked, proof["apply"])
        self.assertEqual(memory.demand, new_memory.demand)
        self.assertEqual(anchor, new_anchor)
        self.assertEqual(sig[:6]+sig[9:], signature[:6]+signature[9:])
        r._memory[SPEC.identifier] = (sig, new_memory, new_anchor)
        self.assertEqual(r.sample()["gains"], proof["apply"])
        self.change("WINDOW", "on")
        fallback = r.sample()
        self.assertFalse(fallback["safe"])
        picked, _, _, _ = r._pid_room_phase(
            SPEC, cfg, fallback, native, sig, new_memory, anchor, **kw)
        self.assertEqual(picked, old)

    async def test_auto_and_approval_share_the_live_proof_guard(self):
        r = self.runtime
        raw = r.raw()
        raw["pid_calibration_method"] = "adaptive_auto"
        raw["mode_settings"]["heat"]["pid_calibration_method"] = "adaptive_auto"
        r.manager.entry.options[MODEL.SETTINGS][SPEC.identifier] = raw
        sample = r.sample()
        observer = r.evidence()
        r._pid_adaptive_samples[SPEC.identifier] = sample
        proof = store.make_proof(r.cfg, observer.snapshot(), sample["context"], r.now)
        self.assertIsNotNone(proof)
        proof.update(generation=sample["generation"], room_scope=sample["room_scope"])
        r.native_report(mode="heat", action="heating")
        self.assertFalse(await r._pid_adaptive_apply(SPEC, proof))
        r.native_report(mode="off", action="off")
        self.assertTrue(await r._pid_adaptive_apply(SPEC, proof))
        self.assertEqual(r.sample()["room_requested"], proof["apply"])

    def test_scopes_are_separate_for_every_supported_mode_and_contact_inventory(self):
        r = self.runtime
        sample = r.sample()
        boundary = sample["room_boundary"]
        import json
        contexts = set()
        for mode, metric in (("heat", "temperature"), ("cool", "temperature"),
                             ("dry", "humidity"), ("humidify", "humidity"),
                             ("fan_only", "co2"), ("fan_only", "pm25")):
            context = json.loads(sample["room_base_context"])
            context.update(mode=mode, metric=metric)
            variant = {**sample, "context": json.dumps(context)}
            selection = gains.scope(r.cfg, variant, boundary)
            contexts.add(selection["key"])
        self.assertEqual(len(contexts), 6)
        cfg = {**r.cfg, "pid_learn_room_closed": False}
        self.assertIsNone(gains.scope(cfg, sample, boundary))
        self.runtime.extra_states[f["DOOR"]].attributes["restored"] = True
        self.assertFalse(r.sample()["safe"])

    def test_continuous_transfer_cannot_jump_or_reanchor(self):
        r = self.runtime
        cfg = r.cfg
        rates = {k: cfg[k] * (.95 if k != "kd" else 1.) for k in ("kp", "ki", "kd")}
        current = (cfg["kp"], cfg["ki"], cfg["kd"])
        signature = ("temperature", 22., True, "home", "heat", "home",
                     *current, 600., 120., 120.)
        stable = MODEL.PIDMemory(20., 21., r.now-60., .2, 30.)
        moved = gains.transition(signature, stable, r.now-300., rates, now=r.now,
                                 target=22., increasing=True, sample_seconds=300.,
                                 binary=False, verified_off=False, transfer=MODEL.pid_bumpless)
        self.assertIsNotNone(moved)
        self.assertEqual(moved[1].demand, stable.demand)
        self.assertEqual(moved[2], r.now-300.)
        self.assertIsNone(gains.transition(signature, stable, r.now-300., rates, now=r.now,
                                          target=22., increasing=True, sample_seconds=300.,
                                          binary=True, verified_off=False, transfer=MODEL.pid_bumpless))


if __name__ == "__main__":
    unittest.main()
