# 修复材料保管仓

本地保管仓为文物数字修复工作室保存原始扫描、课堂预览和来源记录。每个封存版本拥有自己独立的材料清单，待收件可在封存前复核。课堂包只能包含经过独立审批的具体预览，档案包由管理员经办。程序用同一内容指纹识别不同路径的复用，原始扫描和来源记录的内容不得通过其他预览路径复制到课堂包。

## 运行

需要 Python 3.11、SQLite 3.37 及以上版本和支持目录文件描述符的 Unix 文件系统。程序使用标准库。在项目根目录运行。

```sh
python3 -m conservault --help
python3 -B -m unittest discover -s tests -v
python3 -m compileall -q conservault
PYTHONPATH=. python3 -B tests/acceptance.py
PYTHONPATH=. python3 -B tests/migration_acceptance.py
```

端到端示例使用临时目录和合成件，办理实际封存、复核、交付、完整性隔离和恢复。材料本身不会作为程序执行。`tests/migration_acceptance.py` 专门走查指纹格式迁移的分批、续跑、并行提交、切换闸门与离线核对。

## 开设工作台

应把本地命令视为受操作系统保护的管理接口，在受信任的工作站上运行。操作权限以工作站用户和文件系统保护为边界。命令的人员编号使用工作室岗位登记，在事先受控的操作环境中进行授权判断。不同人员应由值班工作流确认身份。仓库、缓存和临时区只供运行用户使用。向外部保管人员交付时，先准备独立的受限目录。输入和输出路径的父目录应使用真实目录。

```sh
mkdir -p -m 700 local
python3 -m conservault vault --root local/vault init archivist
python3 -m conservault vault --root local/vault staff-set workshop restorer --actor archivist
python3 -m conservault vault --root local/vault staff-set supervisor reviewer --actor archivist
python3 -m conservault vault --root local/vault item-register bronze-handle 合成铜柄 --actor archivist
python3 -m conservault describe --input fixtures/catalog.json --source fixtures/model > local/incoming.json
python3 -m conservault vault --root local/vault stage bronze-intake --input local/incoming.json --source fixtures/model --actor workshop
python3 -m conservault vault --root local/vault stage-seal bronze-intake --actor workshop
```

编目接口接受材料编号、已封存父版本、来件编号、办理原因及文件目录。首版父版本为 0。每份附带内容位于分类同名目录 `scan`、`preview` 或 `provenance`。预览属于同份清单中的某个原始扫描，只支持 UTF-8 说明和简单三列坐标文本。生成的申报清单包含文件长度和 SHA-256。保管操作拒绝未申报项目、链接、路径冲突、执行权限、失配指纹和过量数据。直接入库和先收件再封存使用同一套完整性规则。已封存版本不再修改，更新需引用最新父版本。

## 交付

用 `packet-request` 申请课堂或档案交付，提供 `packet`、`item`、`revision`、`audience`、`paths`、`label` 和 UTC Unix 秒格式的 `until`。选择范围精确到当版文件路径，`classroom` 只包含可用的预览，`archive` 由管理员经办。另一名有复核资格的人员使用 `packet-review` 确认。随后用 `export-queue` 和 `export-prepare` 准备交付包。每份 ZIP 都有可核验清单，课堂 ZIP 不包含原件路径。管理员可用 `custody-proof` 取得历史交付指纹，接收方通过可信途径取得指纹后可独立验证文件。

`handoff` 要求提前登记此次操作的独立编号和目标目录。若复制后程序退出但完成记录尚未写入，可在同一目录用原编号重试。成功移交后的副本如果丢失，应重新登记移交。程序从未覆盖同名的其他内容。权限撤销、超期、材料冻结、对象隔离以及新的受限引用都会影响未来的出库。已交给另一方保存的文件仍需要按实际交付记录追查和处置。

## 复核与恢复

`inspect-version --hold` 和分批 `scrub` 可对照已封存指纹。隔离同一内容会影响所有引用该内容的版本。需要另一名有权限的人员提供一致原件或复核已恢复内容后才可解除。日常值班可先看 `stage-impact`、`packet-diagnose`、`item-summary` 和 `impact`。

`reconcile-list` 区分等待准备、实际已写入但尚未登记、缺少缓存、异常缓存和已撤回缓存。管理员可用 `reconcile-export` 恢复和隔离。索引副本通过 `backup-index` 导出并使用 `verify-index` 核对，可用 `compare-index` 和现有实物比较。索引副本只包含档案和审计数据，原始内容另由保管仓持有。恢复到生产环境前需核对实物、权限和未确认移交记录。

## 指纹格式迁移

保管期限长于软件版本，指纹表示需要随算法标识演进而迁移，但封存事实和已外发记录不可改写。系统内部始终以裸 SHA-256 十六进制作为对象主键（旧清单 `format: 1`）；新格式为带算法标识的 `sha256:<64 位十六进制>`（新清单 `format: 2`）。两者是同一实物的两种表示，归一化后指向同一个 `blob`、同一条隔离决定、同一组课堂分级与待件引用，不会被当成新内容。旧封存清单、旧 ZIP 清单和已保存的交付指纹保持原样，`manifest`、`verify-packet`、`verify-index` 等旧查验入口始终可用。

新入库编目可显式选择新格式（默认仍是旧格式，保证既有流程不变）：

```sh
python3 -m conservault describe --input fixtures/catalog.json --source fixtures/model \
  --fingerprint-format algid > local/incoming-algid.json
```

`intake` 与 `stage` 在迁移并行期同时接受两种表示；同一来件编号仅指纹表示不同的重复提交会返回原封存版本（`representation_replayed: true`）。带 `sha256:` 前缀的指纹也可直接用于 `hold-object`、`restore-object`、`impact`、`classroom-aliases`、`inspect-version` 等以对象为键的命令，命令内部归一到裸摘要。

历史档案的新完整性凭证按批次建立，作业方式与 `scrub` 相同，可随时中断、续跑：

```sh
python3 -m conservault vault --root local/vault migration-begin winter-mig [bronze-handle] --actor supervisor
python3 -m conservault vault --root local/vault migration-step winter-mig 2 --actor supervisor   # 位置参数或 --limit
python3 -m conservault vault --root local/vault migration-resume winter-mig --limit 50 --actor supervisor
python3 -m conservault vault --root local/vault migration-status winter-mig --actor reviewer
python3 -m conservault vault --root local/vault migration-ledger --state awaiting_review --actor reviewer
python3 -m conservault vault --root local/vault migration-runs --actor archivist
```

每个对象都先重新读取保管区实物并复算 SHA-256，一致才写入 `verified` 凭证（`fingerprint` 为 `sha256:` 形式）；对象缺失、内容变化或读取失败分别记为 `missing`、`changed`、`read_error`，凭证停在 `awaiting_review` 并注明原因，原有 `blob.held`/隔离状态一律不变。等待有依据复核的对象，在经 `restore-object` 等旧流程还原或确认实物后，由有权限人员凭证据重核：

```sh
python3 -m conservault vault --root local/vault migration-recheck <sha256 或 sha256: 指纹> "复核依据" --actor supervisor
```

运维通过 `migration-policy` 查看 `advanced`、`awaiting_review`、`unstarted`、`held_objects` 与 `cutover_ready`。只有当前全部已登记对象都取得经实物核对的凭证时，管理员才能执行 `migration-cutover` 把新写入切到仅接受算法标识格式（`legacy_fingerprint_disabled` 会拒绝旧格式新写入）；切换前已登记的待件仍可正常 `stage-seal`。如需退回并行受理，使用 `migration-cutover --rollback --reason <原因>`，全程写入审计。切换不会解除任何隔离，新格式索引也不能单独作为放行依据。

迁移台账可导出为带自校验摘要的 JSON 凭证副本，并在项目外离线核对（`--vault` 指向保管仓根目录时会逐对象复算实物）：

```sh
python3 -m conservault vault --root local/vault migration-export --output local/migration-ledger.json --actor archivist
python3 -m conservault verify-migration --source local/migration-ledger.json [--sha256 <文件指纹>] [--vault local/vault]
```

`verify-migration`（别名 `migration-verify`）校验台账自校验摘要、新旧指纹绑定、计数一致，并可对照实物；任何不一致都以 `ledger_integrity`/`ledger_objects_unverified` 拒绝。重复执行迁移或重复导出不会改变封存清单、版本指纹、交付记录与隔离事实；新格式课堂/档案包的 `catalog.json` 带 `format: 2` 和算法标识指纹，而已经交付的旧 ZIP 继续用其保存的裸 SHA-256 经 `verify-packet` 查验。`backup-index` 导出的索引副本包含迁移批次与凭证表，`verify-index` 同样覆盖 format 2 清单。旧版（user_version 902）保管仓首次用本版 `init` 打开时会自动补齐迁移表与 `revision.digest_format`/`content_token` 列，历史封存指纹原样保留。
