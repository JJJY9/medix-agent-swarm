# MediX API 参考

> 完整 REST API 列表；README 只保留常用入口。

## API 接口

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/status` | 健康检查、模型配置、鉴权/费用配置、知识库状态 |
| POST | `/api/chat` | 同步问答，返回完整结果（支持 `context` 与 `enable_swarm`） |
| POST | `/api/chat/stream` | SSE 流式问答：分诊、急症预检、用药安全提示、科室开始/完成、汇总 Token 与最终结果 |
| GET | `/api/auth/verify` | 校验访问令牌（受保护） |
| POST | `/api/sessions` | 新建会话 |
| GET | `/api/sessions` | 历史列表：`q` 搜索、`limit`/`offset` 分页、`favorite=1` 收藏筛选、`days=N` 时间范围、`archived=true` 查看已归档、`tag=标签` 标签筛选、`profile=档案` 患者档案筛选、`risk=medium\|high\|emergency` 按风险等级及以上筛选、用量与反馈汇总；每条会话附带风险等级 |
| GET | `/api/tags` | 未归档会话的标签与数量 |
| GET | `/api/session-profiles` | 会话中出现过的档案名及数量（含已删除档案留下的历史名字） |
| GET | `/api/profile-names` | 所有数据表中出现过的档案名（含已删除档案留下的历史名字） |
| GET | `/api/sessions/export` | 导出全部会话、消息与元数据为 JSON |
| GET | `/api/sessions/export.csv` | 按 `q`/`favorite`/`days`/`archived`/`tag`/`profile`/`risk` 筛选导出会话列表 CSV（带 BOM，含风险等级） |
| POST | `/api/maintenance/purge` | 删除指定天数以前的会诊及其消息，并同步清理长期记忆与会诊总结（不可恢复，写入审计；本地备份不受影响） |
| POST | `/api/sessions/import` | 导入备份 JSON（会话、档案、指标、目标、提醒、症状、用药、疫苗接种、就诊预约、就诊记录、化验结果、过敏史、慢病清单、复查计划、打卡与操作审计；重复记录跳过） |
| GET | `/api/templates/{kind}` | 下载 CSV 导入模板（`metrics`/`symptoms`/`medications`/`reminders`/`lab-results`/`allergies`，带 BOM 与示例行） |
| GET | `/api/backups` | 列出本地自动备份（最多 50 份，含大小与修改时间） |
| POST | `/api/backups` | 立即创建一份本地备份（受 `MEDIX_BACKUP_KEEP` 保留策略约束） |
| GET | `/api/backups/{name}/inspect` | 恢复前预检：校验 SHA-256，汇总会话/消息/档案/指标/化验/用药等数量并返回警告（含「备份不包含附件」提示与附件总量） |
| POST | `/api/backups/{name}/restore` | 恢复指定本地备份（校验文件名与 SHA-256，重复记录跳过，写入审计） |
| DELETE | `/api/backups/{name}` | 删除指定本地备份（需 `confirm=true`，校验文件名，写入审计） |
| GET | `/api/sessions/{id}/messages` | 读取会话消息（优先读 SQLite；`limit=0` 返回全部） |
| GET | `/api/profiles` | 常用患者档案列表（服务端持久化） |
| GET | `/api/family/overview` | 家庭健康总览：按档案汇总最近指标、用药打卡、待办提醒、近期症状、疫苗接种、下次就诊、就诊记录、化验异常、复查计划、慢病清单与会诊（含最近一次会诊风险与 `attention` 关注提示，`days`，默认 7；成员按关注级别排序） |
| GET | `/api/family/compare/export.csv` | 导出家庭指标对比 CSV（`metric`/`days`，带 BOM，每位成员一行） |
| GET | `/api/family/compare` | 家庭指标对比：按档案统计指定指标在近 N 天的平均值、最近记录与次数（`metric`/`days`） |
| GET | `/api/family/overview/export.csv` | 导出家庭健康总览 CSV（带 BOM，每位成员一行） |
| GET | `/api/health/dossier.md` | 导出单个患者的健康档案 Markdown（健康提示、档案信息、过敏史、慢病清单、复查计划、近期就诊、连续记录、指标目标、最近指标、最近化验、症状、用药与依从率、疫苗接种、就诊预约、提醒、就医资料、近期会诊风险，`profile`/`days`） |
| GET | `/api/health/emergency-card` | 急救信息卡：按档案生成一页式可打印 HTML，含血型、年龄性别、活动过敏、在用药物（抗凝/抗血小板标注）、慢病与紧急联系人（`profile`） |
| POST | `/api/attachments` | 上传就医资料附件（JPG/PNG/WebP/PDF，单文件 ≤10 MB，`profile`/`kind`/`ref_id`/`note`，仅保存在本机 `data/attachments`） |
| GET | `/api/attachments` | 附件列表（可按 `profile`/`kind`/`ref_id`/`linked`/`start`/`end` 与关键字 `q`（含关联记录）筛选，按 `sort`（最新/最早/大小/名称）排序并分页，不返回文件内容；关联记录附 `ref_label` 摘要，并标记文件是否缺失 `file_missing`；同时返回 `total_count` 与 `total_size`） |
| GET | `/api/attachments/counts` | 按就诊/化验记录统计已关联附件数量，并返回类型分布与总大小 |
| POST | `/api/attachments/link` | 批量关联附件到同一档案的就诊/化验记录（`ids` 1–200 个，`ref_id` 为记录 ID，0 表示取消关联；仅支持同类型附件） |
| GET | `/api/attachments/{id}/file` | 读取附件原文件（`inline`，`Cache-Control: no-store`） |
| DELETE | `/api/attachments/{id}` | 删除附件登记并清理本机文件 |
| PATCH | `/api/attachments/{id}` | 更新附件备注（`note`，最多 300 字，空白清空） |
| GET | `/api/attachments/export.csv` | 导出附件清单 CSV（带 BOM、关联摘要与文件状态，支持 `profile`/`kind`/`ref_id`/`start`/`end`/`q`/`linked`/`sort`） |
| GET | `/api/attachments/export.zip` | 导出附件包（可选 `ids`，最多 200 个，仅导出选中附件）：ZIP 内含 `manifest.json`（含每个文件的 SHA-256）与可读取文件，缺失/不可读文件只记入清单；总大小上限 200 MB，限流 6 次/分钟 |
| GET | `/api/attachments/integrity` | 检查附件登记与本地文件：缺失文件、大小不一致、孤儿文件与最近写入数量 |
| POST | `/api/attachments/cleanup` | 清理没有数据库登记的孤儿文件（需 `confirm=true` 与预检的 `expected_orphans`，10 分钟内新文件保留） |
| GET | `/api/health/dossier-family.md` | 导出全部患者档案的 Markdown（每位成员一份，包含「未指定档案」的记录，`days`） |
| POST | `/api/profiles` | 新增或覆盖患者档案（`name`、`context`） |
| PATCH | `/api/profiles/{name}` | 重命名患者档案并同步健康指标 |
| DELETE | `/api/profiles/{name}` | 删除患者档案 |
| POST | `/api/tools/bmi` | 计算 BMI（身高 cm、体重 kg） |
| POST | `/api/tools/egfr` | CKD-EPI 2021 eGFR（年龄、性别、血肌酐、单位） |
| POST | `/api/tools/chads-vasc` | CHA₂DS₂-VASc 评分（年龄、性别与危险因素） |
| POST | `/api/tools/curb65` | CURB-65 评分（年龄、意识、尿素氮、呼吸频率与血压） |
| POST | `/api/tools/phq9` | PHQ-9 抑郁筛查评分（9 个 0–3 答案，第 9 题阳性时 urgent） |
| POST | `/api/tools/gad7` | GAD-7 焦虑筛查评分（7 个 0–3 答案） |
| POST | `/api/tools/audit-c` | AUDIT-C 酒精使用筛查（3 个 0–4 答案，可选 `sex` 使用男女阈值） |
| POST | `/api/tools/mmrc` | mMRC 呼吸困难量表（0–4 级） |
| POST | `/api/tools/cat` | CAT 慢阻肺评估测试（8 个 0–5 答案） |
| POST | `/api/tools/ess` | Epworth 嗜睡量表（8 个 0–3 答案） |
| POST | `/api/tools/has-bled` | HAS-BLED 房颤抗凝出血风险评分（年龄与危险因素） |
| POST | `/api/tools/gcs` | GCS 格拉斯哥昏迷评分（睁眼/语言/运动） |
| POST | `/api/tools/wells-dvt` | Wells 深静脉血栓概率评分 |
| POST | `/api/tools/child-pugh` | Child-Pugh 肝硬化严重程度评分 |
| POST | `/api/tools/wells-pe` | Wells 肺栓塞概率评分 |
| POST | `/api/tools/interactions` | 药物相互作用检查（药物列表 + 可选过敏史，可从用药清单与补充信息中的过敏史一键带入） |
| POST | `/api/tools/qsofa` | qSOFA 脓毒症风险筛查（呼吸频率、收缩压、意识状态） |
| POST | `/api/tools/fib-4` | FIB-4 肝纤维化指数（年龄、AST、ALT、血小板） |
| POST | `/api/tools/apri` | APRI 肝纤维化指数（AST、血小板与可选 AST 正常上限） |
| POST | `/api/tools/meld` | 经典 MELD 终末期肝病评分（胆红素、INR、肌酐、透析） |
| POST | `/api/tools/eag` | 由 HbA1c 估算平均血糖 eAG（mg/dL 与 mmol/L） |
| POST | `/api/tools/stop-bang` | STOP-BANG 阻塞性睡眠呼吸暂停筛查（8 项） |
| POST | `/api/tools/padua` | Padua 内科住院患者静脉血栓风险评分 |
| POST | `/api/tools/abcd2` | ABCD2 TIA 后短期卒中风险评分 |
| POST | `/api/tools/morse-fall` | Morse 跌倒风险评分 |
| GET | `/api/metrics` | 健康指标记录（可按 `profile` / `metric` / `days` 筛选，`q` 按备注/档案关键字搜索；`limit`/`offset` 分页，默认最近 100 条；每条附带 `critical_alerts` 危急值提示与 `context` 测量情境） |
| GET | `/api/metrics/latest` | 每种指标类型最新的一条记录（可按 `profile`/`days` 筛选，忽略未来时间，用于首页速览、最近指标与会诊上下文） |
| GET | `/api/metrics/summary` | 指定指标在范围内的条数、平均/最高/最低、最新值、上一周期均值、目标与达标条数（`profile`/`metric`/`days`）；步数与饮水量另返回今日累计（`daily_total`/`daily_count`/`daily_within_target`） |
| GET | `/api/reports/weekly` | 近 N 天健康小结：指标汇总与分情境均值（血压晨起/睡前、血糖空腹/餐后）、症状统计、用药打卡与依从率、未服次数与 Top 原因、化验异常、危急值、疫苗到期、复查计划、就诊预约/记录、慢病清单、会诊次数与风险、待办提醒（`profile`/`days`，1–90） |
| GET | `/api/timeline` | 健康时间线：指标、症状、用药打卡、疫苗接种、就诊预约、化验结果、复查计划、就诊记录与会诊按时间倒序合并，指标附带目标偏差标记、化验附带偏高/偏低标记、会诊附带风险等级（`profile`/`days`/`limit`/`date`/`type`/`only_alert`/`only_risk`/`q`） |
| GET | `/api/timeline/export.csv` | 导出健康时间线 CSV（带 BOM，含异常列，可按 `profile`/`days`/`date`/`type`/`only_alert`/`only_risk`/`q` 筛选） |
| GET | `/api/health/insights` | 规则化健康提示：近 N 天危急值、在用药物安全（相互作用/过敏）、指标未达标、体重趋势、晨晚血压差、用药依从、化验异常、重度症状、高危会诊、复查/疫苗/就诊/提醒逾期与近期安排，按危急→需关注→提示排序（`profile`/`days`，默认 30） |
| GET | `/api/health/data-quality` | 健康数据质量检查：化验缺单位、重复用药/疫苗/复查计划、逾期提醒、过期或缺货药物、附件文件缺失、大小不一致与同名同大小重复（`profile` 可选） |
| GET | `/api/health/bp-monitoring` | 家庭血压监测：统计晨起/睡前时段完成度、整体与晨晚均值、晨晚收缩压差并列出未测时段（`profile`/`days`/`start`，仅统计记录、不判断达标） |
| GET | `/api/health/visit-prep` | 复诊准备单：按档案与天数汇总上次就诊、异常指标与化验、症状、用药与未服原因、过敏与慢病、待办复查，并生成问题清单与 Markdown 文本（`profile`/`days`，1–180） |
| GET | `/api/health/visit-prep/print` | 复诊准备单打印版：单页 HTML，可用浏览器打印或另存为 PDF（`profile`/`days`） |
| GET | `/api/health/search` | 全局健康搜索：按关键字跨指标、症状、用药、化验、疫苗、预约、复查、就诊、过敏、慢病、提醒与就医资料（含附件关联就诊/化验，结果可直接预览）搜索（`q`/`profile`/`limit`，省略 `profile` 搜索全部档案，每类最多返回 20 条） |
| GET | `/api/health/search/export.csv` | 导出全局健康搜索结果 CSV（带 BOM；`q`/`profile`，最多 200 条） |
| GET | `/api/health/calendar` | 健康月历：按天汇总指标、症状、用药打卡、会诊、提醒完成情况、疫苗、预约、化验、复查、就诊记录与异常数（未达标指标/重度症状/高危会诊/异常化验，`profile`/`month`，格式 YYYY-MM） |
| GET | `/api/health/calendar/export.csv` | 导出健康月历 CSV（带 BOM，按天列出指标、症状、用药、会诊、提醒、疫苗、预约、化验、复查、就诊与异常，`profile`/`month`） |
| GET | `/api/health/streak` | 健康记录连续天数：当前连续、最长连续、今日是否记录与近 30 天记录天数（`profile`） |
| POST | `/api/metrics` | 新增血压、体重、血糖、体温、心率、血氧、腰围、睡眠时长、步数、饮水量或 PHQ-9/GAD-7 评分（血压/血糖可带 `context` 测量情境；响应含 `critical_alerts` 危急值提示） |
| POST | `/api/metrics/quick-parse` | 解析一句话健康记录（如「血压 150/95 早上」「血糖 7.8 空腹」），只返回预览不写入；无法识别时返回 `code` 与提示 |
| GET | `/api/symptoms` | 症状日记（可按 `profile`/`days` 筛选，`limit`/`offset` 分页） |
| POST | `/api/symptoms` | 新增症状（症状、0–10 程度、记录时间与备注） |
| PATCH | `/api/symptoms/{id}` | 更新症状记录 |
| DELETE | `/api/symptoms/{id}` | 删除症状记录 |
| GET | `/api/symptoms/export.csv` | 导出症状日记 CSV（带 BOM，可按 `profile`/`days` 筛选） |
| POST | `/api/symptoms/import` | 从导出的 CSV 格式导入症状，重复记录自动跳过 |
| GET | `/api/vaccinations` | 疫苗接种记录（可按 `profile` 筛选，按接种日期倒序，`limit` 默认 1000） |
| POST | `/api/vaccinations` | 新增疫苗接种记录（疫苗名称、剂次 1–20、接种日期、下一剂日期与备注） |
| PATCH | `/api/vaccinations/{id}` | 部分更新疫苗接种记录 |
| DELETE | `/api/vaccinations/{id}` | 删除疫苗接种记录 |
| GET | `/api/vaccinations/export.csv` | 导出疫苗接种 CSV（带 BOM，可按 `profile` 筛选） |
| POST | `/api/vaccinations/{id}/reminder` | 为下一剂创建提前 7 天的接种提醒；已有未完成提醒时直接返回 |
| GET | `/api/appointments` | 就诊预约列表（可按 `profile`/`status` 筛选，`upcoming=true` 只看未过期的待就诊） |
| POST | `/api/appointments` | 新增就诊预约（主题、科室、医生、地点、时间、状态与备注） |
| PATCH | `/api/appointments/{id}` | 部分更新就诊预约（含完成、取消与恢复待就诊） |
| DELETE | `/api/appointments/{id}` | 删除就诊预约 |
| GET | `/api/appointments/export.csv` | 导出就诊预约 CSV（带 BOM，可按 `profile` 筛选） |
| POST | `/api/appointments/{id}/reminder` | 为待就诊预约创建提前 1 天的提醒；已有未完成提醒时直接返回 |
| GET | `/api/lab-results` | 化验结果列表（可按 `profile`/`item`/`panel`/`days` 筛选，`limit`/`offset` 分页，附带参考范围、偏高/偏低与危急值标记） |
| GET | `/api/lab-results/latest` | 每个化验项目最近一次结果（可按 `profile` 筛选） |
| POST | `/api/lab-results` | 新增化验结果（分组、项目、数值、单位、参考上下限、检测时间与机构） |
| PATCH | `/api/lab-results/{id}` | 部分更新化验结果 |
| DELETE | `/api/lab-results/{id}` | 删除化验结果 |
| GET | `/api/lab-results/export.csv` | 导出化验结果 CSV（带 BOM，可按 `profile`/`item`/`panel`/`days` 筛选） |
| POST | `/api/lab-results/import` | 从导出的 CSV 格式导入化验结果，重复记录自动跳过 |
| GET | `/api/allergies` | 过敏史列表（可按 `profile`/`active_only`/`kind`/`q` 筛选） |
| POST | `/api/allergies` | 新增过敏史（过敏原、反应、严重程度、类型、发现时间与备注） |
| PATCH | `/api/allergies/{id}` | 部分更新过敏史 |
| DELETE | `/api/allergies/{id}` | 删除过敏史 |
| GET | `/api/allergies/export.csv` | 导出过敏史 CSV（带 BOM，可按 `profile` 筛选） |
| POST | `/api/allergies/import` | 从导出的 CSV 格式导入过敏史，重复记录自动跳过 |
| GET | `/api/care-items` | 复查计划列表（可按 `profile`/`active_only`/`overdue` 筛选，附带倒计时与逾期标记） |
| POST | `/api/care-items` | 新增复查计划（项目、间隔天数、上次完成与下次复查日期） |
| PATCH | `/api/care-items/{id}` | 部分更新复查计划 |
| POST | `/api/care-items/{id}/done` | 记录复查完成、按间隔自动顺延下次日期，并自动创建下次复查提醒 |
| DELETE | `/api/care-items/{id}` | 删除复查计划 |
| GET | `/api/care-items/export.csv` | 导出复查计划 CSV（带 BOM，可按 `profile` 筛选） |
| POST | `/api/care-items/{id}/reminder` | 为复查计划创建提前 7 天的提醒；已有未完成提醒时直接返回 |
| GET | `/api/visits` | 就诊记录列表（可按 `profile`/`days`/`q` 筛选，附带下次复诊倒计时） |
| POST | `/api/visits` | 新增就诊记录（日期、科室、医生、机构、诊断、医嘱、处方、下次复诊与备注） |
| PATCH | `/api/visits/{id}` | 部分更新就诊记录 |
| POST | `/api/visits/{id}/schedule-followup` | 按下次复诊日期一键创建预约与提前 1 天提醒（重复调用复用已有安排） |
| DELETE | `/api/visits/{id}` | 删除就诊记录 |
| GET | `/api/visits/export.csv` | 导出就诊记录 CSV（带 BOM，可按 `profile` 筛选） |
| GET | `/api/conditions` | 慢病/健康问题清单（可按 `profile`/`active_only`/`status` 筛选） |
| POST | `/api/conditions` | 新增慢病记录（名称、ICD-10、确诊日期、状态、严重程度与备注） |
| PATCH | `/api/conditions/{id}` | 部分更新慢病记录 |
| POST | `/api/conditions/{id}/apply-template` | 按慢病类型（高血压/糖尿病/慢性肾脏病/血脂异常）一键生成复查计划与指标目标，已有项目自动跳过 |
| DELETE | `/api/conditions/{id}` | 删除慢病记录 |
| GET | `/api/conditions/export.csv` | 导出慢病清单 CSV（带 BOM，可按 `profile` 筛选） |
| GET | `/api/medications` | 用药清单（可按 `profile`/`active_only` 筛选，`days` 指定依从统计范围 1–365，默认 7；`limit`/`offset` 分页；附带库存、库存单位、低库存阈值、有效期与缺货/临期提示） |
| POST | `/api/medications` | 新增药物（名称、剂量、频次、备注、在用状态，可选库存、库存单位、低库存阈值、有效期与开始/停药日期；响应含 `safety` 相互作用/过敏提示） |
| PATCH | `/api/medications/{id}` | 更新药物记录（含库存与有效期；手动设置库存会重置历史打卡的扣减基线；响应含 `safety` 安全提示） |
| DELETE | `/api/medications/{id}` | 删除药物记录 |
| POST | `/api/medications/{id}/reminder` | 为低库存（`kind=stock`）或临期（`kind=expiry`）药物创建提醒；已有未完成提醒时直接返回 |
| GET | `/api/medications/export.csv` | 导出用药清单 CSV（带 BOM，可按 `profile`/`active_only`/`status=active\|inactive`/`q` 筛选，`q` 匹配药名、剂量、频次、备注与档案；含今日/近 7 天次数、最近服用时间、近 7 天应服次数、依从率、库存、库存单位、低库存阈值、有效期、开始/停药日期与库存/效期提示） |
| POST | `/api/medications/import` | 从导出的 CSV 格式导入用药，重复记录自动跳过 |
| GET | `/api/medications/{id}/logs` | 某个药物的用药打卡记录（按服用时间倒序，可按 `days` 筛选） |
| GET | `/api/medications/{id}/history` | 某个药物的变更历史（创建、剂量/频次调整、启停与日期变化，按时间倒序） |
| POST | `/api/medications/{id}/logs` | 记录一次用药（可带 `taken_at`/`note`，默认当前时间） |
| POST | `/api/medications/{id}/skip` | 记录一次未服及原因（`forget`/`side_effect`/`worry_side_effect`/`cost`/`inconvenient`/`other`；不计入已服次数、不扣库存） |
| GET | `/api/medications/skip-reasons` | 未服原因选项（键与中文名） |
| DELETE | `/api/medication-logs/{id}` | 撤销一条用药打卡或未服记录 |
| GET | `/api/medications/logs/export.csv` | 导出用药打卡 CSV（带 BOM，含状态与未服原因，可按 `profile`/`days` 筛选） |
| GET | `/api/medication-logs` | 用药打卡记录（跨药物，按服用时间倒序，可按 `profile`/`days` 筛选） |
| PATCH | `/api/metrics/{id}` | 更新健康指标记录 |
| DELETE | `/api/metrics/{id}` | 删除健康指标记录 |
| GET | `/api/metrics/export.csv` | 导出健康记录 CSV（带 BOM，可按 `profile`/`metric`/`days`/`q` 筛选） |
| POST | `/api/metrics/import` | 从导出的 CSV 格式导入健康记录，重复记录自动跳过 |
| GET | `/api/metric-targets` | 自定义健康指标目标（可按 `profile` 筛选） |
| PUT | `/api/metric-targets` | 设置或覆盖目标上限（血氧/睡眠/步数/饮水量为下限；血压需同时提供舒张压） |
| DELETE | `/api/metric-targets/{metric}` | 删除某档案某指标的目标（`profile` 查询参数） |
| GET | `/api/reminders` | 随访提醒列表（默认未完成，`include_done=true` 含已完成，`profile` 按档案筛选） |
| GET | `/api/reminders/stats` | 近 N 天到期提醒的完成情况（到期、已完成、待办、逾期与完成率，`profile`/`days`） |
| POST | `/api/reminders/import` | 从导出的 CSV 格式导入随访提醒，重复提醒自动跳过 |
| GET | `/api/reminders/export.csv` | 按筛选导出随访提醒 CSV（带 BOM；支持 `profile`、`include_done`、`q` 关键字、`overdue=true` 只看逾期、`date=YYYY-MM-DD` 指定日期） |
| GET | `/api/reminders/export.ics` | 按筛选导出随访提醒 iCalendar（.ics，重复提醒输出 RRULE） |
| POST | `/api/reminders` | 新增随访提醒（内容 + 日期，可选 `profile`、`session_id` 关联会诊、`medication_id` 关联用药、`advance_days` 提前天数、`repeat_days`/`repeat_until` 重复设置；日期支持 `YYYY-MM-DD` 或 ISO 时间） |
| POST | `/api/reminders/{id}/complete` | 完成提醒；重复提醒会返回自动生成的 `next` |
| POST | `/api/reminders/{id}/reopen` | 把已完成的随访提醒恢复为待完成 |
| PATCH | `/api/reminders/{id}` | 修改随访提醒的内容、日期、备注、档案、提前天数或重复设置 |
| POST | `/api/reminders/{id}/snooze` | 把随访提醒推迟 N 天（`days` 查询参数，默认 7） |
| DELETE | `/api/reminders/{id}` | 删除随访提醒 |
| PATCH | `/api/sessions/{id}` | 重命名会话 |
| PATCH | `/api/sessions/{id}/favorite` | 收藏或取消收藏 |
| PATCH | `/api/sessions/{id}/tags` | 覆盖会话标签（最多 5 个，每个最长 20 字） |
| PATCH | `/api/sessions/{id}/archive` | 归档或移出归档（归档不删除会话） |
| PATCH | `/api/bulk/sessions/archive` | 批量归档/移出归档（最多 200 个） |
| POST | `/api/bulk/sessions/delete` | 批量删除会诊（最多 200 个） |
| PATCH | `/api/bulk/sessions/tags` | 批量覆盖会话标签（最多 200 个） |
| POST | `/api/sessions/{id}/feedback` | 记录会诊意见反馈（`message_id`、`rating`：1 有用 / -1 待改进 / 0 清除、可选 `comment`） |
| GET | `/api/feedback/recent` | 最近的会诊反馈（默认 `rating=-1` 待改进，`profile` 按档案筛选），用于质量复核 |
| GET | `/api/feedback/export.csv` | 导出反馈 CSV（带 BOM，可按 `rating` 筛选） |
| GET | `/api/insights/quality` | 近 N 天质量概览（急症、用药提示、反馈、平均用时与 Token，`profile` 按档案筛选） |
| DELETE | `/api/sessions/{id}` | 删除会话 |
| GET | `/api/usage/daily` | 近 N 天 Token 用量与调用次数（默认 7 天，可用 `favorite=1`/`profile` 筛选） |
| GET | `/api/usage/month` | 本月用量、预算进度与是否超限 |
| GET | `/api/usage/export.csv` | 导出近 N 天按日用量 CSV（含 BOM 与合计行，支持 `favorite`/`profile` 筛选） |
| GET | `/api/knowledge` | 知识库文档与向量块统计 |
| GET | `/api/knowledge/search` | 知识库检索测试（`q` 检索词必填，`top_k` 默认 5，返回来源、相关度与片段，可用 `filter_type` 按文档类型过滤） |
| GET | `/api/knowledge/documents/{filename}/preview` | 预览内置/上传文档前 4000 字（`full=1` 返回全文） |
| PUT | `/api/knowledge/documents/{filename}` | 在线更新上传的 TXT/Markdown 并重建索引 |
| POST | `/api/knowledge/rebuild` | 重建知识库索引（幂等） |
| POST | `/api/knowledge/upload` | 上传文档（multipart，TXT/MD/PDF） |
| POST | `/api/knowledge/upload-batch` | 一次上传最多 10 个文档，全部保存后只重建一次索引 |
| DELETE | `/api/knowledge/documents/{filename}` | 删除上传文档并重建 |
| GET | `/api/diagnose` | 轻量环境自检（Python/依赖/配置/知识库/运行状态） |
| GET | `/api/audit` | 操作审计，支持 `action`、`q`、`start`、`end`、`limit` 筛选，返回可用动作列表 |
| GET | `/api/audit/export.csv` | 按同样筛选条件导出操作审计 CSV（带 BOM） |
| POST | `/api/diagnose/llm` | 用一次最小请求测试模型连通性 |

`/api/chat` 与 `/api/chat/stream` 的最终结果包含 `usage`（`prompt_tokens` / `completion_tokens` / `total_tokens`）与 `llm_calls`，分别汇总任务分解、各科室和最终汇总阶段的用量。`GET /api/sessions` 支持 `limit` / `offset` 分页；`summary` 汇总全部匹配会话（`sessions` 总数、`loaded` 已加载数、轮数、总 Token、调用次数、反馈数与好评率），每条会话也带有各自的 `usage` 与 `llm_calls`。流式接口会在模型调用前额外推送 `triage` 与 `medication_safety` 事件，最终结果的 `medication_safety.alerts` 会随会诊记录保存。`/api/chat` 与 `/api/chat/stream` 支持 `patient_profile`（常用档案名称），成功后会把会话关联到该档案，供历史筛选与就诊摘要使用。

设置 `MEDIX_ACCESS_TOKEN` 后，除 `/api/status` 外的 `/api/*` 都要求携带令牌（`X-Medix-Token` 请求头或 `Authorization: Bearer`），失败返回 401；`GET /api/auth/verify` 可用于校验令牌。令牌不接受 `?token=` 查询参数，避免被 uvicorn 访问日志记录。

`/api/chat` 的 `context` 支持 `age`、`sex`、`duration`、`history`、`medications`、`allergies` 等字段，会注入任务分解和所有科室的提示词，并随会诊记录保存。`enable_swarm=false` 时本次请求跳过多学科协作、直接单科接诊。

`GET /api/sessions/export` 的 JSON（`version: 1`）可直接用于 `POST /api/sessions/import`；导出会同时包含常用患者档案、健康指标、自定义目标、随访提醒、症状日记、用药清单、用药打卡、操作审计（`audit_log`）与归档状态，并附带内容 SHA-256 校验和，导入时自动校验，文件损坏或被修改会返回 400。备份文件可能包含健康与操作记录，请按敏感数据保管；就医资料附件仅保存在本机 `data/attachments`，不包含在 JSON 备份中。设置 `MEDIX_AUTO_BACKUP_HOURS` 后可定期把同样的完整备份写入 `data/backups/`，`MEDIX_BACKUP_KEEP` 控制保留份数（默认 7），`MEDIX_BACKUP_DIR` 可自定义目录；自动备份、立即备份与本地恢复的详细步骤见 [备份与恢复](backup.md)。导入时只接受 user/assistant 消息，已存在的会话编号、档案名称与相同记录会跳过，不覆盖现有记录。单个备份最多 100000 个会话、每个会话最多 10000 条消息，其余数据类上限同为 100000 条。会诊接口默认限流 30 次/分钟，`/api/diagnose/llm` 自检限制 5 次/分钟，附件上传限制 30 次/分钟，超限返回 429 与 `Retry-After`。

前端代码在 `web/` 目录（原生 HTML/CSS/JS，无需构建步骤）。
