# Fluent 批处理 v3：Report Files 与批量设置

- 默认自动识别 Case 里已启用的 **Report Files**。每个求解先写本机临时路径，成功写出 Data 后才以“运行名 + 本次唯一编号 + Report File 名”发布 .out 到原 Case 同级。不会使用旧 Windows 路径、追加旧结果、覆盖 Case 或改动 Report Definitions；只有 Report Plot 没有 Report File 时会提示，不凭名字创建坐标或监控。
- 若 Case 目录不可写，监控自动改存本次 `*-run/monitors` 并告警。Data 位置仍沿用原设置。本次归档始终保留一份报告供后处理，结果清单另记 Case 同级副本。
- Windows GUI：导入 Case 后可直接使用默认设置。双击单项可覆盖监控去向；“批量设置”可给全队列或某个论文绝压分组统一设置监控与迭代数；也可给一个绝压分组指定其已核对的原配 PDF，不改仅后处理行。识别 `D03_M6_P60000Pa_CM_B45` 这类文件/父目录命名，仅用于标签，不写边界或选择 FGM 表。配套 Data、FGM PDF 和目标工况仍需核对。
- Linux：在全新目录解压本版，把已有 TOML 留在原处或用原配置的绝对路径运行（保持配置相对路径含义）。已有兼容旧环境可直接用其 Python；首次安装用 `python3 setup_env.py server`。需有已安装 Fluent 和许可。
  ```bash
  /path/to/python /path/to/new/server/server_batch.py /path/to/current/config.toml --check --reports-beside-case
  /path/to/python /path/to/new/server/server_batch.py /path/to/current/config.toml --reports-beside-case
  ```
- 全局 TOML `[batch.outputs]` 或单工况 `[jobs.outputs]` 可设 `reports_beside_case = false` 使用旧归档目录；命令行开关会为本次所有待求解项开启并清除筛选，不改 TOML。GUI 中的单项/批量覆盖只作用于当前队列，运行与保存中的全局设置可保留。
- 不要在作业运行期间替换旧程序目录。不要将待选 TBD 项或复用基准纳入新计算队列。批跑前检查各 Case 真正使用的 PDF 和迭代数。

## v3.1：运行中追加与每台机器的默认核数

- Windows 图形版求解时仍可「添加 Case」或「导入文件夹」。新行显示「待追加」，可双击改设置；点「追加到本轮」才确认执行。已启动和已确认的行锁定。当前这批保存结束后，下一批使用新 Fluent 会话，沿用本轮核数；前一批异常停止时不会自动启动追加项。退出程序不保存排队列表。
- 「运行与保存 → 本机默认核数 → 应用」立即记住本机默认值。启动确认框中临时更改只影响本轮，不覆盖默认值。服务器和本机分别设一次，范围受各机器可用逻辑核数限制。
- 本次只改 Windows 图形队列；服务器 TOML 版仍按配置运行，默认核心数仍由各作业配置决定。
