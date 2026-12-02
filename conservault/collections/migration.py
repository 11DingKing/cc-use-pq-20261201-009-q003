"""指纹格式迁移：分批核对实物、签发算法标识凭证、续跑与离线校验。

保管事实（封存清单、版本指纹、交付包记录、隔离状态）不在本模块改写范围内：
- 对象主键始终是裸 SHA-256，新指纹 ``sha256:<hex>`` 是同一内容的算法标识表示；
- 只有重新读到实物并复算摘要一致后，才建立 ``verified`` 凭证；
- 缺失、变化或读取失败的对象进入 ``awaiting_review``，原状态原样保留并标出；
- 迁移不修改 ``blob.held`` / ``condition``，新格式索引不会解除任何隔离。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .. import codec as c
from ..files import fingerprint as fp
from ..files import safeio
from ..files.vault import Vault
from ..registry import audit
from . import accessions, staff

SCHEME = fp.FORMAT_ALGID
LEDGER_KIND = "conservault-migration-ledger"
LEDGER_FORMAT = 1
LEDGER_LIMIT = 64 * 1024 * 1024
MAX_SCOPE = 5000

VERDICTS = ("verified", "missing", "changed", "read_error")
REVIEW_STATES = ("verified", "awaiting_review")


# ---------------------------------------------------------------------------
# 写入格式策略（何时可以停止旧格式新写入）
# ---------------------------------------------------------------------------

def write_mode(desk):
    row = desk.row("SELECT value FROM vault_setting WHERE key='fingerprint_write_mode'")
    return row["value"] if row is not None else fp.WRITE_DUAL


def policy_view(desk, actor):
    staff.require(desk, actor, "curator", "reviewer")
    mode = write_mode(desk)
    report = readiness(desk)
    return {
        "write_mode": mode,
        "accepted_formats": [fp.FORMAT_HEX, fp.FORMAT_ALGID]
        if mode == fp.WRITE_DUAL else [fp.FORMAT_ALGID],
        "cutover_ready": report["ready"],
        "readiness": report,
    }


def enforce_new_writes(desk, document):
    """新入库/新待件的入口闸门；已经登记的待件续封不受此限。"""
    if write_mode(desk) != fp.WRITE_ALGID:
        return
    if document.get("format") != fp.MANIFEST_FORMAT[fp.FORMAT_ALGID]:
        raise c.Error(
            "legacy_fingerprint_disabled",
            "保管仓已切换到算法标识指纹，停止接收旧格式新写入；请重新生成 sha256: 前缀清单",
            write_mode=fp.WRITE_ALGID,
        )


# ---------------------------------------------------------------------------
# 推进情况与切换就绪度
# ---------------------------------------------------------------------------

def readiness(desk):
    rows = desk.list(
        "SELECT b.digest,b.length,b.held,c.status AS credential_status,c.reason "
        "FROM blob b LEFT JOIN fingerprint_credential c ON c.digest=b.digest ORDER BY b.digest"
    )
    total = len(rows)
    advanced = sum(1 for row in rows if row["credential_status"] == "verified")
    awaiting = [dict(row) for row in rows if row["credential_status"] == "awaiting_review"]
    unstarted = [dict(row) for row in rows if row["credential_status"] is None]
    held = sum(1 for row in rows if row["held"])
    sample = [{"digest": row["digest"], "reason": row["reason"], "held": bool(row["held"])}
              for row in (awaiting + unstarted)[:10]]
    return {
        "total_objects": total,
        "advanced": advanced,
        "awaiting_review": len(awaiting),
        "unstarted": len(unstarted),
        "held_objects": held,
        "ready": total > 0 and advanced == total,
        "blocking_sample": sample,
    }


def ledger(desk, actor, *, after="", limit=25, state=None, item=None):
    staff.require(desk, actor, "curator", "reviewer")
    c.required(state is None or state in REVIEW_STATES, "invalid_input", "凭证状态不在可选范围")
    clauses = ["c.digest>?"]
    params = [after]
    if state is not None:
        clauses.append("c.status=?")
        params.append(state)
    if item is not None:
        accessions.item_record(desk, item)
        clauses.append("EXISTS (SELECT 1 FROM material m WHERE m.digest=c.digest AND m.item=?)")
        params.append(item)
    rows = desk.list(
        "SELECT c.*, b.held AS blob_held, b.restricted AS blob_restricted, "
        "(SELECT count(*) FROM material m WHERE m.digest=c.digest) AS reference_count "
        "FROM fingerprint_credential c JOIN blob b ON b.digest=c.digest "
        "WHERE " + " AND ".join(clauses) + " ORDER BY c.digest LIMIT ?",
        (*params, limit + 1),
    )
    entries = [dict(row) for row in rows[:limit]]
    return {
        "credentials": entries,
        "next": entries[-1]["digest"] if len(rows) > limit else None,
        "summary": readiness(desk),
    }


def runs(desk, actor, *, after="", limit=25):
    staff.require(desk, actor, "curator", "reviewer")
    rows = desk.list("SELECT * FROM migration_run WHERE id>? ORDER BY id LIMIT ?",
                     (after, limit + 1))
    records = []
    for row in rows[:limit]:
        records.append(view(desk, row["id"], run=row))
    return {"runs": records, "next": records[-1]["id"] if len(rows) > limit else None}


# ---------------------------------------------------------------------------
# 分批迁移作业（与 scrub 同构，可中断续跑）
# ---------------------------------------------------------------------------

def job(desk, code):
    row = desk.row("SELECT * FROM migration_run WHERE id=?", (c.identifier(code),))
    if row is None:
        raise c.Error("migration_missing", "不存在此指纹迁移批次")
    return row


def counts(desk, code):
    rows = desk.list(
        "SELECT coalesce(verdict,'pending') AS key,count(*) AS n FROM migration_member "
        "WHERE run=? GROUP BY key", (code,),
    )
    result = {key: 0 for key in ("pending", *VERDICTS)}
    result.update({row["key"]: row["n"] for row in rows})
    return result


def view(desk, code, run=None):
    row = run or job(desk, code)
    totals = counts(desk, code)
    return {**dict(row), "counts": totals, "total": sum(totals.values())}


def begin(desk, actor, code, item=None):
    staff.require(desk, actor, "curator", "reviewer")
    if item is not None:
        accessions.item_record(desk, item)
    previous = desk.row("SELECT * FROM migration_run WHERE id=?", (c.identifier(code),))
    if previous is not None:
        c.required((previous["item"], previous["actor"], previous["scheme"]) == (item, actor, SCHEME),
                    "migration_conflict", "迁移批次编号已有不同受理范围或经办人")
        return view(desk, code)
    if item is None:
        refs = desk.list("SELECT digest,length FROM blob ORDER BY digest LIMIT ?", (MAX_SCOPE + 1,))
    else:
        refs = desk.list(
            "SELECT DISTINCT b.digest,b.length FROM material m JOIN blob b USING(digest) "
            "WHERE m.item=? ORDER BY b.digest LIMIT ?", (item, MAX_SCOPE + 1),
        )
    c.required(0 < len(refs) <= MAX_SCOPE, "migration_scope",
                "请按材料缩小迁移范围，或先封存材料")
    desk.run(
        "INSERT INTO migration_run(id,item,actor,scheme,fingerprint_format,created,capture_through) "
        "VALUES (?,?,?,?,?,?,?)",
        (code, item, actor, SCHEME, fp.FORMAT_ALGID, desk.now, refs[-1]["digest"]),
    )
    desk.db.executemany(
        "INSERT INTO migration_member(run,digest,length) VALUES (?,?,?)",
        [(code, row["digest"], row["length"]) for row in refs],
    )
    audit(desk, "migration_started", actor, code,
          {"item": item, "objects": len(refs), "scheme": SCHEME})
    return view(desk, code)


def verify_object(vault, digest, length):
    """实际读取对象并复算摘要；返回 ``(verdict, reason)``，不抛对象级异常。"""
    try:
        with vault.object_directory(digest) as folder:
            try:
                result = safeio.read_at(folder, digest, private=True)
            except c.Error as exc:
                if exc.code == "unsafe_path":
                    return "missing", "object_missing"
                return "read_error", f"read_failed:{exc.code}"
            except OSError as exc:  # 读取中断等底层 IO 问题
                return "read_error", f"read_failed:oserror:{type(exc).__name__}"
    except c.Error as exc:
        if exc.code == "unsafe_path":
            return "missing", "object_missing"
        return "read_error", f"read_failed:{exc.code}"
    except OSError as exc:
        return "read_error", f"read_failed:oserror:{type(exc).__name__}"
    if result.digest != digest:
        return "changed", "content_mismatch"
    if result.size != length:
        return "changed", "length_mismatch"
    return "verified", None


def upsert_credential(desk, digest, length, verdict, run_id, now, reason):
    fingerprint_value = fp.tagged(digest)
    status = "verified" if verdict == "verified" else "awaiting_review"
    existing = desk.row("SELECT digest FROM fingerprint_credential WHERE digest=?", (digest,))
    if existing is None:
        desk.run(
            "INSERT INTO fingerprint_credential(digest,scheme,fingerprint,length,status,reason,"
            "created_run,verified_run,established_at,verified_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (digest, SCHEME, fingerprint_value, length, status, reason, run_id,
             run_id if status == "verified" else None, now,
             now if status == "verified" else None, now),
        )
    else:
        desk.run(
            "UPDATE fingerprint_credential SET fingerprint=?,length=?,status=?,reason=?,"
            "verified_run=CASE WHEN ?='verified' THEN ? ELSE verified_run END,"
            "verified_at=CASE WHEN ?='verified' THEN ? ELSE verified_at END,updated_at=? "
            "WHERE digest=?",
            (fingerprint_value, length, status, reason, verdict, run_id, verdict, now, now, digest),
        )
    return desk.row("SELECT * FROM fingerprint_credential WHERE digest=?", (digest,))


def advance(desk, vault, actor, code, limit):
    staff.require(desk, actor, "curator", "reviewer")
    run = job(desk, code)
    if run["completed"] is not None:
        return {**view(desk, code, run), "processed": 0}
    candidates = desk.list(
        "SELECT digest,length FROM migration_member WHERE run=? AND verdict IS NULL "
        "ORDER BY digest LIMIT ?", (code, limit),
    )
    for row in candidates:
        digest, length = row["digest"], row["length"]
        verdict, reason = verify_object(vault, digest, length)
        blob = desk.row("SELECT held FROM blob WHERE digest=?", (digest,))
        held = int(blob["held"]) if blob is not None else 0
        upsert_credential(desk, digest, length, verdict, code, desk.now, reason)
        desk.run(
            "UPDATE migration_member SET verdict=?,inspected=?,held_at_check=?,reason=? "
            "WHERE run=? AND digest=?",
            (verdict, desk.now, held, reason, code, digest),
        )
    status = view(desk, code, run)
    if not status["counts"]["pending"]:
        desk.run("UPDATE migration_run SET completed=? WHERE id=?", (desk.now, code))
        audit(desk, "migration_completed", actor, code, status["counts"])
        status = view(desk, code)
    return {**status, "processed": len(candidates)}


def status(desk, actor, code, *, after="", limit=25, verdict=None):
    staff.require(desk, actor, "curator", "reviewer")
    run = view(desk, code)
    c.required(verdict is None or verdict in VERDICTS, "invalid_input", "判定状态不在可选范围")
    clause = "m.run=? AND m.digest>?"
    params = [code, after]
    if verdict is not None:
        clause += " AND m.verdict=?"
        params.append(verdict)
    rows = desk.list(
        "SELECT m.digest,m.length,m.verdict,m.inspected,m.reason,m.held_at_check,"
        "c.status AS credential_status,c.fingerprint AS credential_fingerprint "
        "FROM migration_member m LEFT JOIN fingerprint_credential c ON c.digest=m.digest "
        "WHERE " + clause + " ORDER BY m.digest LIMIT ?",
        (*params, limit + 1),
    )
    entries = [dict(row) for row in rows[:limit]]
    run["entries"] = entries
    run["next"] = entries[-1]["digest"] if len(rows) > limit else None
    run["readiness"] = readiness(desk)
    return run


def recheck(desk, vault, actor, digest, evidence):
    """对等待有依据复核的对象重新实物核对，并记录复核证据。

    只有复算一致才把凭证推进到 verified；隔离状态始终不由本操作改变。
    """
    staff.require(desk, actor, "curator", "reviewer")
    digest = fp.canonical(digest)
    evidence = c.text(240)(evidence)
    blob = desk.row("SELECT * FROM blob WHERE digest=?", (digest,))
    if blob is None:
        raise c.Error("blob_missing", "未登记此内容指纹")
    verdict, reason = verify_object(vault, digest, blob["length"])
    upsert_credential(desk, digest, blob["length"], verdict, None, desk.now, reason)
    desk.run(
        "UPDATE fingerprint_credential SET reviewed_by=?,review_evidence=?,reviewed_at=? WHERE digest=?",
        (actor, evidence, desk.now, digest),
    )
    credential = desk.row("SELECT * FROM fingerprint_credential WHERE digest=?", (digest,))
    audit(desk, "migration_rechecked", actor, digest, {
        "verdict": verdict, "status": credential["status"], "evidence": evidence,
        "held": bool(blob["held"]),
    })
    return {**dict(credential), "verdict": verdict, "reason": reason,
            "advanced": credential["status"] == "verified", "blob_held": bool(blob["held"])}


# ---------------------------------------------------------------------------
# 切换旧格式新写入闸门
# ---------------------------------------------------------------------------

def cutover(desk, actor, *, rollback=False, reason=None):
    staff.require(desk, actor, "curator")
    if rollback:
        reason = c.text(240)(reason or "")
        prior = write_mode(desk)
        if prior == fp.WRITE_DUAL:
            return {**policy_view(desk, actor), "changed": False, "rolled_back": False}
        desk.run(
            "INSERT INTO vault_setting(key,value) VALUES('fingerprint_write_mode',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (fp.WRITE_DUAL,),
        )
        audit(desk, "migration_cutover_rolled_back", actor, "vault", {"reason": reason})
        return {**policy_view(desk, actor), "changed": True, "rolled_back": True, "reason": reason}
    current = write_mode(desk)
    if current == fp.WRITE_ALGID:
        return {**policy_view(desk, actor), "changed": False}
    ready = readiness(desk)
    c.required(ready["ready"], "migration_not_ready",
               "仍有对象未取得经实物核对的新指纹，不能停止旧格式新写入", readiness=ready)
    desk.run(
        "INSERT INTO vault_setting(key,value) VALUES('fingerprint_write_mode',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (fp.WRITE_ALGID,),
    )
    audit(desk, "migration_cutover", actor, "vault", {"objects": ready["total_objects"]})
    return {**policy_view(desk, actor), "changed": True}


# ---------------------------------------------------------------------------
# 离线凭证台账导出与校验
# ---------------------------------------------------------------------------

def build_ledger(desk):
    credentials = [dict(row) for row in desk.list(
        "SELECT digest,scheme,fingerprint,length,status,reason,created_run,verified_run,"
        "established_at,verified_at,reviewed_by,review_evidence,reviewed_at,updated_at "
        "FROM fingerprint_credential ORDER BY digest")]
    runs = []
    for row in desk.list("SELECT * FROM migration_run ORDER BY id"):
        run = dict(row)
        run["counts"] = counts(desk, row["id"])
        runs.append(run)
    summary = readiness(desk)
    return {
        "kind": LEDGER_KIND,
        "ledger_format": LEDGER_FORMAT,
        "algorithm": fp.ALGORITHM,
        "fingerprint_format": SCHEME,
        "exported_at": desk.now,
        "summary": {key: summary[key] for key in (
            "total_objects", "advanced", "awaiting_review", "unstarted", "held_objects", "ready")},
        "runs": runs,
        "credentials": credentials,
    }


def export_ledger(registry, actor, output, now):
    output = Path(os.path.abspath(output))
    c.required(not output.is_relative_to(Path(os.path.abspath(registry.root))),
               "ledger_path", "迁移凭证副本须写到仓库外")
    with registry.transaction(now, writable=False) as desk:
        staff.require(desk, actor, "curator")
        payload = build_ledger(desk)
        checksum = c.checksum(payload)
        document = {**payload, "ledger_checksum": checksum}
        content = c.encode(document)
    c.required(len(content) <= LEDGER_LIMIT, "ledger_size", "迁移凭证台账超出容量限制")
    with safeio.open_root(output.parent, private=True) as folder:
        try:
            safeio.install_bytes(folder, output.name, content)
        except FileExistsError:
            raise c.Error("ledger_exists", "迁移凭证台账目标文件已存在") from None
    return {**payload["summary"], "sha256": hashlib.sha256(content).hexdigest(),
            "length": len(content), "ledger_checksum": checksum, "file": output.name}


def verify_ledger(path, expected=None, vault_root=None):
    path = Path(path)
    with safeio.open_root(path.parent) as folder:
        data = safeio.read_at(folder, path.name, max_size=LEDGER_LIMIT, private=False)
    if expected is not None:
        c.required(expected == data.digest, "ledger_integrity", "迁移凭证台账与外部封存指纹不符")
    try:
        document = c.read_json(data.bytes_)
    except c.Error:
        raise c.Error("ledger_layout", "迁移凭证台账不是有效 UTF-8 JSON") from None
    c.required(type(document) is dict, "ledger_layout", "迁移凭证台账结构无效")
    c.required(document.get("kind") == LEDGER_KIND and document.get("ledger_format") == LEDGER_FORMAT,
               "ledger_layout", "不是本项目的迁移凭证台账")
    c.required(document.get("algorithm") == fp.ALGORITHM
               and document.get("fingerprint_format") == SCHEME,
               "ledger_layout", "台账指纹算法标识不受支持")
    checksum = document.get("ledger_checksum")
    body = {key: value for key, value in document.items() if key != "ledger_checksum"}
    c.required(type(checksum) is str and c.checksum(body) == checksum,
               "ledger_integrity", "迁移凭证台账自校验摘要不成立")
    credentials = document.get("credentials")
    c.required(type(credentials) is list and len(credentials) <= safeio.MAX_ITEMS * 1000,
               "ledger_layout", "台账凭证列表无效")
    seen = set()
    object_failures = []
    objects_checked = 0
    verified = awaiting = 0
    for row in credentials:
        c.required(type(row) is dict, "ledger_layout", "凭证条目结构无效")
        digest = c.sha(row.get("digest"))
        c.required(row.get("fingerprint") == fp.tagged(digest), "ledger_binding",
                   "新指纹与旧 SHA-256 主键不能相互证明", digest=digest)
        c.required(row.get("scheme") == SCHEME and row.get("status") in REVIEW_STATES,
                   "ledger_layout", "凭证状态或方案无效", digest=digest)
        c.required(type(row.get("length")) is int and 1 <= row["length"] <= safeio.MAX_FILE,
                   "ledger_layout", "凭证长度无效", digest=digest)
        c.required(digest not in seen, "ledger_layout", "台账含重复对象", digest=digest)
        seen.add(digest)
        if row["status"] == "verified":
            verified += 1
            if vault_root is not None:
                objects_checked += 1
                try:
                    Vault(Path(vault_root)).check_blob(digest, row["length"])
                except c.Error as exc:
                    object_failures.append({"digest": digest, "error": exc.code})
        else:
            awaiting += 1
    summary = document.get("summary") or {}
    c.required(summary.get("advanced") == verified and summary.get("awaiting_review") == awaiting
               and summary.get("total_objects") == len(credentials),
               "ledger_integrity", "台账汇总计数与凭证条目不一致")
    c.required(not object_failures, "ledger_objects_unverified",
               "部分新指纹无法与保管仓实物互证", failures=object_failures[:10])
    return {
        "sha256": data.digest, "length": data.size, "ledger_checksum": checksum,
        "credentials": len(credentials), "verified": verified, "awaiting_review": awaiting,
        "objects_checked": objects_checked, "objects_verified": objects_checked - len(object_failures),
        "vault_checked": vault_root is not None,
    }
