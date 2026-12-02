from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import zipfile
from contextlib import contextmanager
from pathlib import Path

from conservault import codec as c
from conservault.collections import accessions, chronicle, condition, handoff, migration, tray
from conservault.files import custody, describe, fingerprint as fp

from support import CURATOR, FIXTURES, ITEM, RESTORER, REVIEWER, START, Lab

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def zipfile_reader(path):
    with zipfile.ZipFile(path) as archive:
        yield archive


class MigrationBatch(Lab):
    def test_batch_verifies_real_objects_and_issues_algid_credentials(self):
        self.admit()
        begin = self.cmd(migration.begin, REVIEWER, "winter-mig", ITEM)
        self.assertEqual(begin["total"], 4)
        self.assertEqual(begin["counts"]["pending"], 4)
        first = self.cmd(migration.advance, self.vault, REVIEWER, "winter-mig", 2)
        self.assertEqual(first["processed"], 2)
        self.assertEqual(first["counts"]["verified"], 2)
        self.assertEqual(first["counts"]["pending"], 2)
        rest = self.cmd(migration.advance, self.vault, REVIEWER, "winter-mig", 10)
        self.assertEqual(rest["processed"], 2)
        self.assertEqual(rest["counts"]["pending"], 0)
        self.assertIsNotNone(rest["completed"])
        ledger = self.cmd(migration.ledger, CURATOR, after="", limit=25)
        self.assertEqual(ledger["summary"]["advanced"], 4)
        self.assertEqual(len(ledger["credentials"]), 4)
        for row in ledger["credentials"]:
            self.assertEqual(row["status"], "verified")
            self.assertEqual(row["fingerprint"], fp.tagged(row["digest"]))
            self.assertEqual(fp.canonical(row["fingerprint"]), row["digest"])
            self.assertGreaterEqual(row["reference_count"], 1)
        page = self.cmd(migration.status, REVIEWER, "winter-mig", after="", limit=2, verdict="verified")
        self.assertEqual(len(page["entries"]), 2)
        self.assertIsNotNone(page["next"])

    def test_resume_continues_pending_and_completed_run_is_idempotent(self):
        self.admit()
        self.cmd(migration.begin, REVIEWER, "resume-run")
        self.assertEqual(self.cmd(migration.advance, self.vault, REVIEWER, "resume-run", 1)["processed"], 1)
        # 同编号重开返回同一批次，未处理成员仍在。
        again = self.cmd(migration.begin, REVIEWER, "resume-run")
        self.assertEqual(again["counts"]["pending"], 3)
        done = self.cmd(migration.advance, self.vault, REVIEWER, "resume-run", 10)
        self.assertEqual(done["counts"]["verified"], 4)
        self.assertEqual(self.cmd(migration.advance, self.vault, REVIEWER, "resume-run", 10)["processed"], 0)
        # 新批次重复迁移同一范围：凭证不重复、事实不变。
        self.cmd(migration.begin, CURATOR, "repeat-run", ITEM)
        repeated = self.cmd(migration.advance, self.vault, CURATOR, "repeat-run", 10)
        self.assertEqual(repeated["counts"]["verified"], 4)
        count = self.cmd(lambda desk: desk.row(
            "SELECT count(*) AS n FROM fingerprint_credential")["n"])
        self.assertEqual(count, 4)

    def test_repeated_migration_does_not_change_sealed_facts(self):
        self.admit()
        before = self.cmd(chronicle.sealed_manifest, REVIEWER, ITEM, 1)
        head_before = self.cmd(lambda desk: desk.row(
            "SELECT head FROM item WHERE code=?", (ITEM,))["head"])
        for run in ("first-mig", "second-mig"):
            self.cmd(migration.begin, CURATOR, run, ITEM)
            self.cmd(migration.advance, self.vault, CURATOR, run, 10)
        after = self.cmd(chronicle.sealed_manifest, REVIEWER, ITEM, 1)
        self.assertEqual(after, before)
        head_after = self.cmd(lambda desk: desk.row(
            "SELECT head FROM item WHERE code=?", (ITEM,))["head"])
        self.assertEqual(head_after, head_before)
        revisions = self.cmd(
            lambda desk: [dict(r) for r in desk.list(
                "SELECT number,fingerprint,digest_format FROM revision ORDER BY number")])
        self.assertEqual([(r["number"], r["digest_format"]) for r in revisions], [(1, fp.FORMAT_HEX)])

    def test_missing_and_changed_objects_await_evidence_and_original_entry_stays_open(self):
        self.admit()
        missing = self.digest("preview/intro.txt")
        changed = self.digest("scan/handle.dat")
        self.blob_path(missing).unlink()
        self.blob_path(changed).write_bytes(b"tampered original bytes")
        self.cmd(migration.begin, REVIEWER, "damage-mig", ITEM)
        report = self.cmd(migration.advance, self.vault, REVIEWER, "damage-mig", 10)
        self.assertEqual(report["counts"]["missing"], 1)
        self.assertEqual(report["counts"]["changed"], 1)
        self.assertEqual(report["counts"]["verified"], 2)
        waiting = self.cmd(migration.ledger, REVIEWER, after="", limit=25, state="awaiting_review")
        reasons = {row["digest"]: row["reason"] for row in waiting["credentials"]}
        self.assertEqual(reasons[missing], "object_missing")
        self.assertEqual(reasons[changed], "content_mismatch")
        # 迁移本身不触碰隔离状态。
        held = self.cmd(lambda desk: {r["digest"]: r["held"]
                                      for r in desk.list("SELECT digest,held FROM blob")})
        self.assertTrue(all(value == 0 for value in held.values()))
        # 原有查验入口仍可对照旧清单发现偏差并隔离。
        inspection = self.cmd(condition.check_revision, self.vault, REVIEWER, ITEM, 1, True, now=START + 1)
        self.assertFalse(inspection["all_valid"])
        cases = self.cmd(condition.cases, REVIEWER, after=0, limit=10, state="open")
        self.assertEqual({row["digest"] for row in cases["cases"]}, {missing, changed})
        # 新凭证仍停在等待复核，没有被新索引“自动放行”。
        still_waiting = self.cmd(migration.ledger, CURATOR, state="awaiting_review")
        self.assertEqual({row["digest"] for row in still_waiting["credentials"]}, {missing, changed})
        # 另一名有权限人员凭一致原件还原（旧隔离流程），再做迁移复核。
        self.cmd(condition.restore, self.vault, CURATOR, missing, "重新核对合成说明原件",
                 self.input / "preview/intro.txt", now=START + 2)
        self.cmd(condition.restore, self.vault, CURATOR, changed, "重新核对合成扫描原件",
                 self.input / "scan/handle.dat", now=START + 3)
        reviewed_missing = self.cmd(migration.recheck, self.vault, REVIEWER, missing,
                                     "原件已由管理员独立还原并复核", now=START + 4)
        reviewed_changed = self.cmd(migration.recheck, self.vault, REVIEWER, fp.tagged(changed),
                                    "带算法标识引用复核同一对象", now=START + 5)
        self.assertTrue(reviewed_missing["advanced"])
        self.assertTrue(reviewed_changed["advanced"])
        self.assertEqual(reviewed_changed["digest"], changed)
        summary = self.cmd(migration.policy_view, CURATOR)["readiness"]
        self.assertTrue(summary["ready"])
        self.assertEqual(summary["awaiting_review"], 0)
    def test_held_healthy_object_gets_credential_but_quarantine_and_scope_hold(self):
        self.admit()
        preview = self.digest("preview/shape.xyz")
        self.hold(preview)
        self.cmd(migration.begin, REVIEWER, "held-mig")
        report = self.cmd(migration.advance, self.vault, REVIEWER, "held-mig", 10)
        self.assertEqual(report["counts"]["verified"], 4)
        entry = self.cmd(migration.status, REVIEWER, "held-mig", limit=10, verdict="verified")
        held_member = next(row for row in entry["entries"] if row["digest"] == preview)
        self.assertEqual(held_member["held_at_check"], 1)
        credential = self.cmd(migration.ledger, CURATOR, state="verified", limit=25)
        self.assertTrue(all(row["blob_held"] == 1 or row["digest"] != preview for row in credential["credentials"]))
        # 切换闸门不因隔离对象而失败（其实物可证），但切换不解除隔离。
        cut = self.cmd(migration.cutover, CURATOR)
        self.assertTrue(cut["changed"])
        blob = self.cmd(lambda desk: dict(desk.row(
            "SELECT held FROM blob WHERE digest=?", (preview,))))
        self.assertEqual(blob["held"], 1)
        open_case = self.cmd(condition.current, preview)
        self.assertIsNotNone(open_case)
        # 课堂申请仍被同一隔离决定阻止——表示差异不扩大可交付范围。
        self.error("blob_held", self.request, "held-pack", paths=["preview/shape.xyz"])

    def test_algid_submission_converges_to_same_decision_and_new_artifacts_show_format(self):
        self.admit()
        legacy_spec = self.statement()
        algid_same = fp.convert_statement(legacy_spec, fp.FORMAT_ALGID)
        replay = self.admit(algid_same, now=START + 1)
        self.assertTrue(replay["replayed"])
        self.assertTrue(replay["representation_replayed"])
        self.assertEqual(replay["revision"], 1)
        revisions = self.cmd(lambda desk: [dict(r) for r in desk.list(
            "SELECT number FROM revision WHERE item=? ORDER BY number", (ITEM,))])
        self.assertEqual([r["number"] for r in revisions], [1])
        # 新提交使用新格式，形成引用同一实物集合的新版本。
        algid_new = fp.convert_statement(
            self.statement(parent=1, submission="algid-lab", reason="新指纹格式入库"), fp.FORMAT_ALGID)
        admitted = self.admit(algid_new, now=START + 2)
        self.assertEqual(admitted["revision"], 2)
        self.assertEqual(admitted["digest_format"], fp.FORMAT_ALGID)
        sealed_old = self.cmd(chronicle.sealed_manifest, REVIEWER, ITEM, 1)
        self.assertEqual(sealed_old["manifest_format"], 1)
        self.assertEqual(sealed_old["fingerprint_format"], fp.FORMAT_HEX)
        self.assertTrue(all(not row["digest"].startswith("sha256:") for row in sealed_old["sealed"]["files"]))
        sealed_new = self.cmd(chronicle.sealed_manifest, REVIEWER, ITEM, 2)
        self.assertEqual(sealed_new["manifest_format"], 2)
        self.assertEqual(sealed_new["fingerprint_format"], fp.FORMAT_ALGID)
        self.assertTrue(all(row["digest"].startswith("sha256:") for row in sealed_new["sealed"]["files"]))
        # 带前缀的指纹在隔离/影响查询中归一到同一对象。
        impact = self.cmd(condition.impact, REVIEWER, fp.tagged(self.digest("scan/handle.dat")), after=0, limit=10)
        self.assertEqual(impact["blob"]["digest"], self.digest("scan/handle.dat"))
        self.assertGreaterEqual(impact["total_references"], 2)
        # 新格式版本的课堂包仍是只有预览的批准范围，ZIP 清单标明 format 2。
        self.request("algid-pack", number=2)
        self.approve("algid-pack")
        exported = self.export("algid-pack", "algid-export")
        package = self.vault.packet_file("algid-export")
        verified = custody.verify(package, exported["digest"])
        self.assertEqual(verified["manifest_format"], 2)
        self.assertEqual(verified["fingerprint_format"], fp.FORMAT_ALGID)
        self.assertEqual(verified["files"], 1)
        with zipfile_reader(package) as archive:
            catalog = json.loads(archive.read("catalog.json"))
            self.assertEqual(catalog["format"], 2)
            self.assertEqual(catalog["files"][0]["digest"],
                             fp.tagged(self.digest("preview/shape.xyz")))
            self.assertEqual(archive.namelist(), ["catalog.json", "preview/shape.xyz"])
        # 表示变化不能把受限原件带进课堂范围。
        self.error("restricted_material", self.request, "scope-pack", number=2,
                   paths=["scan/handle.dat"])

    def test_cutover_gate_enforces_new_format_and_queued_draft_still_seals(self):
        self.admit()
        self.error("migration_not_ready", self.cmd, migration.cutover, CURATOR)
        self.error("outside_scope", self.cmd, migration.cutover, REVIEWER)
        # 切换前登记的旧格式待件。
        draft = self.stage("legacy-draft", self.statement(parent=1, submission="draft-legacy"))
        self.assertEqual(draft["state"], "queued")
        self.cmd(migration.begin, REVIEWER, "gate-mig")
        self.cmd(migration.advance, self.vault, REVIEWER, "gate-mig", 10)
        cut = self.cmd(migration.cutover, CURATOR)
        self.assertTrue(cut["changed"])
        self.assertEqual(self.cmd(migration.policy_view, CURATOR)["write_mode"], fp.WRITE_ALGID)
        # 切换后的旧格式直接入库被拒绝。
        legacy = self.statement(parent=1, submission="legacy-after-cut")
        self.error("legacy_fingerprint_disabled", self.admit, legacy, START + 2)
        # 切换前已受理的待件仍可续封，不被闸门关闭入口。
        finished = self.cmd(tray.finish, self.vault, RESTORER, "legacy-draft", now=START + 3)
        self.assertEqual(finished["revision"], 2)
        self.assertEqual(finished["state"], "admitted")
        # 新格式写入成功。
        algid = fp.convert_statement(
            self.statement(parent=2, submission="algid-after-cut"), fp.FORMAT_ALGID)
        admitted = self.admit(algid, now=START + 4)
        self.assertEqual(admitted["revision"], 3)
        # 管理员可凭理由回滚旧格式渠道，回滚后旧格式写入恢复。
        rolled = self.cmd(migration.cutover, CURATOR, rollback=True, reason="补录旧渠道批次", now=START + 5)
        self.assertTrue(rolled["changed"])
        self.assertEqual(rolled["write_mode"], fp.WRITE_DUAL)
        restored_legacy = self.statement(parent=3, submission="legacy-rollback")
        self.assertEqual(self.admit(restored_legacy, now=START + 6)["revision"], 4)

    def test_offline_ledger_export_verify_tamper_and_external_binding(self):
        self.admit()
        self.cmd(migration.begin, CURATOR, "ledger-mig")
        self.cmd(migration.advance, self.vault, CURATOR, "ledger-mig", 10)
        folder = self.root / "ledger-out"
        folder.mkdir(mode=0o700)
        ledger_path = folder / "migration-ledger.json"
        exported = migration.export_ledger(self.registry, CURATOR, ledger_path, START)
        self.assertEqual(exported["advanced"], 4)
        report = migration.verify_ledger(ledger_path)
        self.assertEqual((report["credentials"], report["verified"]), (4, 4))
        self.assertFalse(report["vault_checked"])
        checked = migration.verify_ledger(ledger_path, expected=exported["sha256"],
                                          vault_root=self.vault.root)
        self.assertEqual((checked["objects_checked"], checked["objects_verified"]), (4, 4))
        with self.assertRaises(c.Error) as ctx:
            migration.verify_ledger(ledger_path, expected="0" * 64)
        self.assertEqual(ctx.exception.code, "ledger_integrity")
        tampered = folder / "tampered.json"
        tampered.write_bytes(ledger_path.read_bytes().replace(
            b'"status":"verified"', b'"status":"awaiting_review"', 1))
        with self.assertRaises(c.Error):
            migration.verify_ledger(tampered)
        self.error("ledger_exists", migration.export_ledger, self.registry, CURATOR, ledger_path, START + 1)

    def test_midway_new_ingest_is_caught_by_later_run_and_scope_does_not_expand(self):
        self.admit()
        self.cmd(migration.begin, REVIEWER, "early-run", ITEM)
        self.cmd(migration.advance, self.vault, REVIEWER, "early-run", 2)
        # 迁移进行中教师新入库一件带新内容的版本。
        model2 = self.root / "model2"
        shutil.copytree(FIXTURES / "model", model2)
        new_scan = model2 / "scan" / "handle-v2.dat"
        new_scan.write_bytes(b"midway captured original scan bytes\n")
        catalog2 = copy.deepcopy(self.raw)
        catalog2.update(parent=1, submission="midway-capture", reason="迁移途中新入库")
        catalog2["files"].append(
            {"path": "scan/handle-v2.dat", "classification": "scan", "display": "中途新扫描"})
        spec2 = describe.produce(catalog2, model2)
        admitted2 = accessions.intake(self.registry, self.vault, RESTORER, spec2, model2, START + 1)
        self.assertEqual(admitted2["revision"], 2)
        # 早批次只覆盖冻结时的 4 个对象，续跑完成。
        early = self.cmd(migration.advance, self.vault, REVIEWER, "early-run", 10)
        self.assertEqual(early["counts"]["verified"], 4)
        view = self.cmd(migration.policy_view, CURATOR)
        self.assertEqual(view["readiness"]["total_objects"], 5)
        self.assertEqual(view["readiness"]["unstarted"], 1)
        self.assertFalse(view["cutover_ready"])
        # 新批次覆盖中途入库对象后全部推进。
        self.cmd(migration.begin, CURATOR, "catchup-run", ITEM)
        catchup = self.cmd(migration.advance, self.vault, CURATOR, "catchup-run", 10)
        self.assertEqual(catchup["counts"]["verified"], 5)
        self.assertTrue(self.cmd(migration.policy_view, CURATOR)["cutover_ready"])
        # 旧交付包在迁移后仍按原清单与旧指纹查验。
        self.request("old-classroom", number=1)
        self.approve("old-classroom")
        exported = self.export("old-classroom", "old-export")
        delivered = handoff.deliver(self.registry, self.vault, RESTORER, "old-handoff",
                                    "old-export", self.output, START + 2)
        package_path = self.output / delivered["file"]
        self.assertEqual(package_path.stat().st_mode & 0o777, 0o600)
        verified = custody.verify(package_path, exported["digest"])
        self.assertEqual(verified["manifest_format"], 1)
        self.assertEqual(verified["fingerprint_format"], fp.FORMAT_HEX)
        with zipfile_reader(package_path) as archive:
            self.assertEqual(archive.namelist(), ["catalog.json", "preview/shape.xyz"])
        # 中途新原件同样不得借新表示进入课堂包。
        self.error("restricted_material", self.request, "midway-scope", number=2,
                   paths=["scan/handle-v2.dat"])

    def test_parallel_old_and_new_representations_converge_to_one_decision(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        legacy = self.statement()
        algid = fp.convert_statement(legacy, fp.FORMAT_ALGID)
        barrier = Barrier(2)

        def submit(spec):
            barrier.wait(timeout=5)
            try:
                return self.admit(spec)
            except c.Error as exc:
                return {"error": exc.code}

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [f.result(timeout=10) for f in [
                pool.submit(submit, legacy), pool.submit(submit, algid)]]
        self.assertFalse(any("error" in result for result in results), results)
        self.assertEqual([result["revision"] for result in results], [1, 1])
        self.assertEqual(sum(1 for result in results if result["replayed"]), 1)
        rows = self.cmd(lambda desk: [dict(r) for r in desk.list(
            "SELECT number,digest_format FROM revision WHERE item=? ORDER BY number", (ITEM,))])
        self.assertEqual(len(rows), 1)
        # 无论哪条路径先写入，对象主键只有同一份实物集合。
        blobs = self.cmd(lambda desk: desk.list("SELECT digest FROM blob ORDER BY digest"))
        self.assertEqual(len(blobs), 4)

    def test_cli_migration_commands_through_subprocess(self):
        self.admit()
        vault = self.vault.root
        env = {**os.environ, "PYTHONPATH": str(PROJECT_ROOT)}

        def run(*args):
            return subprocess.run([sys.executable, "-B", "-m", "conservault", *args],
                                 cwd=PROJECT_ROOT, env=env, capture_output=True, text=True,
                                 timeout=20, check=True)

        out = run("vault", "--root", str(vault), "migration-begin", "cli-run",
                  "--item", ITEM, "--actor", REVIEWER)
        self.assertEqual(json.loads(out.stdout)["total"], 4)
        out = run("vault", "--root", str(vault), "migrate-step", "cli-run", "4", "--actor", REVIEWER)
        self.assertEqual(json.loads(out.stdout)["counts"]["verified"], 4)
        out = run("vault", "--root", str(vault), "migration-policy", "--actor", CURATOR)
        policy = json.loads(out.stdout)
        self.assertTrue(policy["cutover_ready"])
        ledger_dir = self.root / "cli-ledger"
        ledger_dir.mkdir(mode=0o700)
        ledger_path = ledger_dir / "ledger.json"
        out = run("vault", "--root", str(vault), "migration-export", "--output",
                  str(ledger_path), "--actor", CURATOR)
        exported = json.loads(out.stdout)
        self.assertEqual(exported["advanced"], 4)
        out = run("verify-migration", "--source", str(ledger_path), "--vault", str(vault))
        report = json.loads(out.stdout)
        self.assertEqual(report["objects_verified"], 4)
        out = run("vault", "--root", str(vault), "migration-cutover", "--actor", CURATOR)
        self.assertTrue(json.loads(out.stdout)["changed"])
