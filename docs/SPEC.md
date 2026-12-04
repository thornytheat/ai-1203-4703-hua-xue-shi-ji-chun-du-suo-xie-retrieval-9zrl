# 契约与算法规格说明 (`lab_reagent_synonym`)

## 1. 输入规范与标识符保形

1. **字符级 Offset 对齐**：归一化阶段按基础字符+后续组合标记簇（combining cluster）逐项映射，输出 `char_spans[k] = (orig_start, orig_end)`。所有归一化 Token 满足 `original_text[start_offset:end_offset] == raw_slice`。
2. **前导零字符串保形**：
   - CAS 编号正则：`(?<![0-9])(\d{2,7}-\d{2}-\d)(?![0-9])`，并按标准模 10 校验和验证末位；
   - 试剂库房货号正则：6 位前导零数字串（如 `000108`、`000304`）；
   - 两类标识符在归一化、词典边、SQLite 目录表及 JSON 输出中均以 `str` 存储，严禁转为整数。
3. **容积与纯度归一**：支持 `mL`/`L` 自动折算为整型毫升数，纯度层级顺序为 `LC-MS (6) > HPLC (5) > GR/ACS (4) > AR (3) > CP (2) > LR (1) > TECH (0)`。

## 2. 词典版本控制与同义图谱约束

1. **乐观锁更新协议**：发布词典修订版时必须显式提交 `expected_version`，SQLite 在 `BEGIN IMMEDIATE` 事务内校验 `MAX(version) == expected_version`；不一致立即拒绝并抛出 `StaleLexiconRevisionError`（HTTP `409 Conflict`）。
2. **有向无环图校验**：加载任意版本词典边前执行迭代三色 DFS 环检测；命中自环（`A -> A`）或闭合环（`A -> B -> C -> A`）时中止发布或展开，返回完整闭合环路径 `cycle_path`（HTTP `422 Unprocessable Entity`）。
3. **版本与配置绑定缓存键**：
   `cache_key = sha256(f"v{version}|{entries_digest}|{policy_hash}|hops={max_hops}|decay={hop_decay_base:.4f}|cfg={config_digest}")[:24]`
   任意词典升级或参数调整均会改变 `cache_key`，清空旧展开缓存并递增失效计数。

## 3. 检索、危化门禁与校准融合公式

1. **批不变多路匹配**：语料倒排词频、文档长度与 `avg_doc_len` 在目录初始化时冻结；单条检索与批量检索对每条查询独立计算三路信号：
   - 词项 BM25：`lexical_bm25`（无界非负）
   - CAS/货号精确匹配：`cas_exact_score ∈ {0.0, 1.0}`
   - 纯度兼容性：`purity_compat_score ∈ [0.05, 1.0]`（同级 1.0，高代低轻衰减，低代高重惩罚）
2. **危化管制准入**：对易制毒（二/三类）、易制爆、剧毒按角色安全等级（`L1..L4`）、单次申领量上限、安全培训有效期及库存判定；未登记危化等级默认拒绝（fail-closed）。
3. **尺度不变融合与位置纠偏**：
   - 各通道分别计算并列感知 1-based 秩 `r_c` 与 `[0, 1]` 秩分位数 `q_c`；
   - `rrf_total = (Σ w_c / (k + r_c)) * (k + 1)`，`quant_total = Σ w_c * q_c`；
   - 位置逆倾向系数：`ips(pos) = 1 + 0.14 * ln(1 / max(0.35, decay^(pos - 1)))`；
   - 放大任一原始通道分数任意正倍数 `c > 0` 不改变秩与分位数，从而保持排序严格不变。
4. **温度缩放与 OOD 拒识**：
   - `calibrated_confidence = sigmoid(raw_logit / T)`，验证集上可通过 `fit_temperature_scalar` 最小化二元 NLL 寻找最优温度 `T` 以降低 ECE；
   - 域内能量 `ood_energy = min(1, 0.50 * max_coverage + 0.30 * max_cas_exact + 0.20 * min(1, top_blended))`；无 CAS 精确命中且能量或覆盖度低于阈值时返回 `ood_rejected = True` 与明确原因码。

## 4. 持久化与原子导出

- SQLite 启用 `PRAGMA journal_mode=WAL` 与外键约束；
- 申领账本记录绑定 `lexicon_version`、`policy_hash`、`config_digest` 与 `cache_key`；
- JSON 快照通过同目录临时文件 `flush + fsync + os.replace` 原子替换，并附带 `checksum_sha256`。

## 5. 批量申领单、行确认状态机与暂扣裁定

1. **单上行状态机**：每行维护 `state × revision`，生命周期为
   `PENDING -> CONFIRMED -> WITHDRAWN (-> CONFIRMED ...)`，另有 `DISPUTED`（货号与别名指向不同 CAS，留待核对）、
   `HELD`（连带暂扣）、`UNMATCHED`（OOD 或未命中）。仅 `PENDING`/`WITHDRAWN` 可确认，仅 `CONFIRMED` 可撤回。
2. **乐观锁确认**：确认/撤回必须携带 `expected_revision`，`BEGIN IMMEDIATE` 事务内比对当前 `revision` 与状态，
   不一致则以 `STALE_REVISION` / `STATE_NOT_ALLOWED` 拒绝（HTTP `409`）；同一行并发确认不同货号时仅一个生效。
   撤回使 `revision` 单调递增形成墓碑，迟到的确认记录携带旧 `revision` 必然失败，不能把该行恢复成可领；
   所有尝试（含被拒绝的迟到记录）均落 `requisition_line_events` 留痕。
3. **争议判定**：行内显式货号指向的目录试剂（`sku_pointed`）与别名证据最优候选（`alias_pointed`）CAS 不一致时，
   该行置 `DISPUTED` 并记录双侧凭据与 `tainted_terms`（剔除 CAS/货号字面值后的别名证据项）。
4. **暂扣裁定**：对每条争议行，系统在本批检索依据内裁定连带范围——其余行的命中项与 `tainted_terms` 有交集且
   无单内显式 CAS/货号凭据（`exact_identifier_hit = False`）者一并暂扣（`HELD`）；
   共享别名但有显式标识符独立命中者记入 `spared_lines` 放行。裁定书（争议行、污染证据、暂扣行、放行行与中文依据）
   写入申领单 `adjudications`，被暂扣行回写 `hold_basis`。
