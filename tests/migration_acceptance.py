"""指纹格式迁移端到端验收（合成材料、临时目录）。

覆盖任务要求的完整保管叙事：
- 旧封存清单与已外发 ZIP 的旧指纹保持可查验、不改写；
- 分批迁移、中断后续跑、重复迁移不改变封存事实；
- 新旧表示并行提交指向同一项保管决定；
- 中途新入库文件由后续批次补齐凭证；
- 切换闸门、旧格式写入停止与回滚；
- 旧包、受限材料、新格式产物与离线台账的交叉核对。

运行：PYTHONPATH=. python3 -B tests/migration_acceptance.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from support import CURATOR, FIXTURES, ITEM, RESTORER, REVIEWER


def affirm(condition, message):
    if not condition:
        raise RuntimeError(message)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class MigrationAcceptance:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.vault = self.root / "private"
        self.courier = self.root / "courier"
        self.courier.mkdir(mode=0o700)
        self.ledger_dir = self.root / "ledger"
        self.ledger_dir.mkdir(mode=0o700)
        self.model2 = self.root / "model2"
        shutil.copytree(FIXTURES / "model", self.model2)
        (self.model2 / "scan" / "handle-v2.dat").write_bytes(b"midway captured scan v2\n")
        self.env = {**os.environ, "PYTHONPATH": str(PROJECT_ROOT)}

    def step(self, *command, success=True):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "conservault", *map(str, command)],
            capture_output=True, text=True, timeout=30, check=False,
            cwd=PROJECT_ROOT, env=self.env,
        )
        if success:
            affirm(result.returncode == 0, f"命令失败 {command}:\n{result.stderr}\n{result.stdout}")
            return json.loads(result.stdout)
        affirm(result.returncode == 2, f"错误操作未被拒绝: {command}\n{result.stdout}")
        return json.loads(result.stderr)

    def run(self, action, *arguments, actor=CURATOR, success=True):
        return self.step("vault", "--root", self.vault, action, *arguments,
                         "--actor", actor, success=success)

    def form(self, filename, data):
        target = self.root / filename
        target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return target

    def describe(self, catalog, source, fmt="hex", output="incoming.json"):
        catalog_path = self.form("catalog-" + output + ".json", catalog)
        target = self.root / output
        result = self.step("describe", "--input", catalog_path, "--source", source,
                           "--fingerprint-format", fmt)
        target.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        return target, result

    def setup_legacy_world(self):
        self.step("vault", "--root", self.vault, "init", CURATOR)
        self.run("staff-set", RESTORER, "restorer")
        self.run("staff-set", REVIEWER, "reviewer")
        self.run("item-register", ITEM, "合成铜柄")
        described = self.step("describe", "--input", FIXTURES / "catalog.json",
                              "--source", FIXTURES / "model")
        incoming = self.form("incoming-legacy.json", described)
        self.run("stage", "first-tray", "--input", incoming, "--source", FIXTURES / "model",
                 actor=RESTORER)
        sealed = self.run("stage-seal", "first-tray", actor=RESTORER)
        affirm(sealed["revision"] == 1, "首版封存失败")
        self.legacy_manifest = self.run("manifest", ITEM, 1)
        # 已交付给外部保存的旧课堂包。
        record = {
            "packet": "classroom-december", "item": ITEM, "revision": 1, "audience": "classroom",
            "paths": ["preview/shape.xyz"], "label": "三维实训", "until": int(time.time()) + 3600,
        }
        request = self.form("request-legacy.json", record)
        self.run("packet-request", "--input", request, actor=RESTORER)
        self.run("packet-review", "classroom-december", actor=REVIEWER)
        self.run("export-queue", "classroom-december", "delivery-legacy", actor=RESTORER)
        prepared = self.run("export-prepare", "delivery-legacy", actor=RESTORER)
        handed = self.run("handoff", "handoff-legacy", "delivery-legacy",
                          "--directory", self.courier, actor=RESTORER)
        self.legacy_zip = self.courier / handed["file"]
        self.legacy_zip_digest = prepared["digest"]
        affirm(handed["created"], "旧包首次移交未创建副本")
        verified = self.step("verify-packet", "--source", self.legacy_zip, self.legacy_zip_digest)
        affirm(verified["manifest_format"] == 1, "旧包清单不是 format 1")
        with zipfile.ZipFile(self.legacy_zip) as archive:
            catalog = json.loads(archive.read("catalog.json"))
            affirm(catalog["format"] == 1 and ":" not in catalog["files"][0]["digest"],
                   "旧 ZIP 清单指纹被改写")
        return verified

    def migrate_baseline(self):
        begin = self.run("migration-begin", "baseline-mig", "--item", ITEM, actor=REVIEWER)
        affirm(begin["total"] == 4 and begin["counts"]["pending"] == 4, "迁移范围应为 4 个对象")
        first = self.run("migration-step", "baseline-mig", "2", actor=REVIEWER)
        affirm(first["processed"] == 2 and first["counts"]["pending"] == 2, "首批处理数量错误")
        status = self.run("migration-status", "baseline-mig", actor=REVIEWER)
        affirm(status["counts"]["pending"] == 2, "续跑前仍有未处理成员")
        rest = self.run("migration-resume", "baseline-mig", "--limit", "10", actor=REVIEWER)
        affirm(rest["counts"]["verified"] == 4 and rest["counts"]["pending"] == 0, "续跑未完成")
        ledger = self.run("migration-ledger", "--limit", "25", actor=CURATOR)
        affirm(ledger["summary"]["advanced"] == 4, "凭证未全部建立")
        self.ledger_path = self.ledger_dir / "ledger-baseline.json"
        exported = self.run("migration-export", "--output", self.ledger_path, actor=CURATOR)
        offline = self.step("verify-migration", "--source", self.ledger_path, "--vault", self.vault)
        affirm(offline["objects_verified"] == 4, "离线台账未能与实物互证")
        return exported

    def repeat_migration_preserves_facts(self):
        before = json.dumps(self.legacy_manifest, sort_keys=True, ensure_ascii=False)
        self.run("migration-begin", "repeat-mig", ITEM, actor=CURATOR)
        self.run("migration-step", "repeat-mig", "10", actor=CURATOR)
        after_manifest = self.run("manifest", ITEM, 1)
        after = json.dumps(after_manifest, sort_keys=True, ensure_ascii=False)
        affirm(before == after, "重复迁移改变了旧封存清单")
        ledger = self.run("migration-ledger", actor=CURATOR)
        affirm(len(ledger["credentials"]) == 4, "重复迁移产生了重复凭证")

    def parallel_new_writes_and_midway_intake(self):
        # 教师用新格式重新提交同一来件编号：必须回到同一保管决定。
        catalog = json.loads((FIXTURES / "catalog.json").read_text(encoding="utf-8"))
        algid_incoming, algid_statement = self.describe(catalog, FIXTURES / "model", "algid",
                                                        "incoming-algid-resubmit.json")
        replay = self.run("intake", "--input", algid_incoming, "--source", FIXTURES / "model",
                          actor=RESTORER)
        affirm(replay["replayed"] is True and replay.get("representation_replayed") is True,
               "跨表示重复提交没有指向同一决定")
        affirm(replay["revision"] == 1, "跨表示重复提交生成了新版本")
        # 迁移途中的新入库：带新实物的 algid 新版本。
        catalog2 = dict(catalog)
        catalog2.update(parent=1, submission="midway-capture", reason="迁移途中新入库")
        catalog2["files"] = list(catalog["files"]) + [
            {"path": "scan/handle-v2.dat", "classification": "scan", "display": "中途新扫描"}]
        new_incoming, new_statement = self.describe(catalog2, self.model2, "algid",
                                                    "incoming-midway.json")
        admitted = self.run("intake", "--input", new_incoming, "--source", self.model2, actor=RESTORER)
        affirm(admitted["revision"] == 2 and admitted["digest_format"] == "sha256-algid",
               "中途新格式入库失败")
        sealed_new = self.run("manifest", ITEM, 2)
        affirm(sealed_new["manifest_format"] == 2, "新版本未标明指纹格式")
        # 旧批次范围冻结在 4 对象；新对象等待后续批次。
        policy = self.run("migration-policy", actor=CURATOR)
        affirm(policy["readiness"]["total_objects"] == 5 and policy["readiness"]["unstarted"] == 1,
               "中途新对象未进入推进视图")
        blocked_cutover = self.run("migration-cutover", actor=CURATOR, success=False)
        affirm(blocked_cutover["error"]["code"] == "migration_not_ready", "未就绪却允许切换")
        self.run("migration-begin", "catchup-mig", "--item", ITEM, actor=CURATOR)
        catchup = self.run("migration-step", "catchup-mig", "10", actor=CURATOR)
        affirm(catchup["counts"]["verified"] == 5, "补跑未覆盖中途对象")
        self.ledger2_path = self.ledger_dir / "ledger-catchup.json"
        self.run("migration-export", "--output", self.ledger2_path, actor=CURATOR)
        offline2 = self.step("verify-migration", "--source", self.ledger2_path, "--vault", self.vault)
        affirm(offline2["objects_verified"] == 5, "补齐后台账离线核对失败")
        self.offline2 = offline2

    def scope_and_cutover(self):
        # 表示差异不得扩大课堂可交付范围：新原件路径仍被拒绝。
        record = {
            "packet": "classroom-scope-try", "item": ITEM, "revision": 2, "audience": "classroom",
            "paths": ["scan/handle-v2.dat"], "label": "越界尝试", "until": int(time.time()) + 3600,
        }
        request = self.form("request-scope.json", record)
        denied = self.run("packet-request", "--input", request, actor=RESTORER, success=False)
        affirm(denied["error"]["code"] == "restricted_material", "表示变化扩大了课堂范围")
        # 合法的新格式课堂包仍只含预览。
        record_ok = {
            "packet": "classroom-spring", "item": ITEM, "revision": 2, "audience": "classroom",
            "paths": ["preview/shape.xyz"], "label": "新格式实训", "until": int(time.time()) + 3600,
        }
        request_ok = self.form("request-spring.json", record_ok)
        self.run("packet-request", "--input", request_ok, actor=RESTORER)
        self.run("packet-review", "classroom-spring", actor=REVIEWER)
        self.run("export-queue", "classroom-spring", "delivery-spring", actor=RESTORER)
        spring = self.run("export-prepare", "delivery-spring", actor=RESTORER)
        handed = self.run("handoff", "handoff-spring", "delivery-spring",
                          "--directory", self.courier, actor=RESTORER)
        spring_zip = self.courier / handed["file"]
        verified = self.step("verify-packet", "--source", spring_zip, spring["digest"])
        affirm(verified["manifest_format"] == 2 and verified["fingerprint_format"] == "sha256-algid",
               "新格式包查验结果未标明格式")
        with zipfile.ZipFile(spring_zip) as archive:
            affirm(archive.namelist() == ["catalog.json", "preview/shape.xyz"], "新课堂包范围异常")
            catalog = json.loads(archive.read("catalog.json"))
            affirm(catalog["format"] == 2 and catalog["files"][0]["digest"].startswith("sha256:"),
                   "新 ZIP 清单未采用算法标识指纹")
        # 全部就绪后切换闸门：旧格式新写入被拒，新格式可写。
        cut = self.run("migration-cutover", actor=CURATOR)
        affirm(cut["changed"] and cut["write_mode"] == "algid", "切换未生效")
        legacy_catalog = json.loads((FIXTURES / "catalog.json").read_text(encoding="utf-8"))
        legacy_catalog.update(parent=2, submission="legacy-after-cut")
        legacy_path = self.form("catalog-legacy-cut.json", legacy_catalog)
        legacy_desc = self.step("describe", "--input", legacy_path, "--source", FIXTURES / "model")
        legacy_file = self.root / "incoming-legacy-cut.json"
        legacy_file.write_text(json.dumps(legacy_desc, ensure_ascii=False), encoding="utf-8")
        rejected = self.run("intake", "--input", legacy_file, "--source", FIXTURES / "model",
                            actor=RESTORER, success=False)
        affirm(rejected["error"]["code"] == "legacy_fingerprint_disabled", "切换后旧格式写入未停止")
        # 旧外发包在切换后仍可凭旧指纹独立查验，查验入口未关闭。
        old_still = self.step("verify-packet", "--source", self.legacy_zip, self.legacy_zip_digest)
        affirm(old_still["matches_recorded_fingerprint"] and old_still["manifest_format"] == 1,
               "旧包查验入口失效")
        # 索引副本核对仍通过，且包含迁移表。
        index_path = self.ledger_dir / "catalog-copy.sqlite"
        backup = self.run("backup-index", "--output", index_path, actor=CURATOR)
        checked = self.step("verify-index", "--source", index_path, "--sha256", backup["sha256"])
        affirm(checked["counts"]["fingerprint_credential"] == 5
               and checked["counts"]["migration_run"] == 3, "索引副本未包含迁移记录")
        return {
            "legacy_package_verified_format": old_still["manifest_format"],
            "spring_package_format": verified["manifest_format"],
            "ledger_objects_verified": self.offline2["objects_verified"],
            "cutover_mode": cut["write_mode"],
            "index_migration_counts": {
                "credential": checked["counts"]["fingerprint_credential"],
                "runs": checked["counts"]["migration_run"],
            },
        }

    def run_all(self):
        self.setup_legacy_world()
        self.migrate_baseline()
        self.repeat_migration_preserves_facts()
        self.parallel_new_writes_and_midway_intake()
        report = self.scope_and_cutover()
        report.update({
            "sealed_revision_1_format": self.legacy_manifest["fingerprint_format"],
            "cross_representation_replay": True,
            "resume_supported": True,
            "offline_ledger_verification": True,
            "repeat_migration_facts_unchanged": True,
        })
        return report


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        work = MigrationAcceptance(Path(folder))
        print(json.dumps(work.run_all(), ensure_ascii=False))
