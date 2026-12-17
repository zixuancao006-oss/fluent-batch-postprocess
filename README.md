# Fluent 批处理与后处理

给准备好的 Fluent 算例排队求解并集中保存选定结果。本版默认**仅写新的 `.dat.h5` 和结果清单**，有已启用的 Report File 时也保留原始监控。原始 Case 不改动、不复制；默认不导出动画和完整求解日志。

| 场景 | 入口 |
| --- | --- |
| Windows 桌面或有图形桌面的 Windows 服务器（默认显示 Fluent 求解窗口） | [桌面版说明](desktop/使用说明.md)，双击 `desktop/Start.cmd` |
| Linux 桌面操作 | [桌面版说明](desktop/使用说明.md)，使用 Tk 图形界面 |
| 无人值守 Windows 服务器或 Linux 单节点 | [服务器版说明](server/服务器版使用说明.md)，使用 TOML |

## v3.4 运行中移出算例

图形版批跑时选中还没启动的行，点「移出队列」。待跑、待后处理、待追加和已排入队尾的项都可以移出。当前计算照常进行，其余算例按原顺序继续。移出只取消本次排队，保留磁盘文件。误移后可重新添加并点「追加到本轮」。

一旦后台已开始准备该项，移出就会被拒绝。运行中已启动、已暂停和已完成的行受到保护。此功能适用于图形界面，命令行批次仍按 TOML 运行。

## 便携版升级

等批次全部结束并退出批处理工具，将新版 ZIP **解压到单独目录**。Windows 把原 v3.1、v3.2、v3.2.1 或 v3.3 文件夹（含 `desktop`、`server`）拖到新版 `Update.cmd` 上，核对路径后按 Y。也可单独拖入其中一个程序目录。完成后从原来的入口启动。Linux 可执行 `python3 update.py "/path/to/old"`。

升级器检查原程序的 SHA-256，只替换改动的 Python 程序，保留运行环境、配置、示例、说明、算例和已有结果。若版本不符或有本地修改会停止。要还原，把原目录中新生成的 `.backup-before-v3.4-…` 文件夹拖到同一个 `Update.cmd`，或把备份路径传给 `update.py`。请保留新版解压目录。

Windows 图形版求解时默认显示 Fluent 原生窗口。切到 Fluent 看控制台迭代、残差，以及 Case 中已启用的 Report Plots；启动确认框可明确切换前台/后台，运行中可点「显示 Fluent 窗口」。详见 [运行和监控说明](REPORTS-V3.md#v32运行时显示-fluent-窗口)。

## 首次启动

需安装并授权 Ansys Fluent，以及 Python 3.11 或更新版本（推荐 3.12）。从项目根目录运行 `py -3 setup_env.py desktop`（Windows）或 `python3 setup_env.py desktop`（Linux）；部署服务器版时将 `desktop` 换为 `server`。工具自动找本机 Fluent，也可手动指定程序或设置 `FLUENT_EXE`。不用复制旧电脑的虚拟环境。动画转换 MP4 需要系统 PATH 上的 FFmpeg；保存原生动画文件不需要 FFmpeg。

## 算完后怎么打开？

默认将 Data 放在原 Case 旁。首次同主名保存后，可在 Fluent 里用 **Read → Case & Data** 选择原始 CFF Case。启用的 Report Files 默认另有带唯一编号的同级副本。

- 留空 GUI 全局和单项保存目录、结果名附加标签，CLI 省略 `output_root`、`output_folder`、`output_name`，即可使用默认路径。设置了输出目录时优先用该目录。
- 同名 Data、运行归档或后处理目录已存在时另存 `run-a-iter500.dat.h5`，再重名追加 `-v2`、`-v3`。500 是本轮步数。队列内重复目标或手填的 CLI 输出名冲突会报错。运行期间若 Data 被占用，写出会失败并保留临时目录。
- **续算需指定起始 Data**。旧解保留，同名自动读取仍指向原版本。打开新版本请选本次的 `run.json`，或先读 Case，再单独读对应 Data。旧 `Fluent_Results` 清单仍可打开，升级不会搬动历史结果。
- GUI 对已记录且输入和设置相同的任务显示「已保存」。需要重新计算时可添加新的结果名标签。主动停止后保留带 `-stopped` 的部分结果，不占用正式名称。

```text
cases/
├── run-a.cas.h5
├── run-a.dat.h5
└── run-a-run/
    ├── run.json
    ├── monitors/        # Case 中已启用且本次实际写出的 Report Files
    ├── animations/      # 选择保存且本次实际生成的 Fluent 动画
    └── solve.trn       # 选择保留完整求解日志时
```

桌面版点「打开结果清单」选择 `run.json`，自动找到原 Case 并验证指纹，再配上 Data。如移到另一台电脑，保留相对目录结构，或在界面中选择移过去的**同一个** Case。也可直接在 Fluent 依次 **File → Read → Case**（原始 Case）、**File → Read → Data**（本次结果）。外置的 FGM/PDF 表应一同保存。若 Case 只设了 Report Plot，或没有预设 Solution Animation，最终 Data 不能补出历史监控或动画。

仅支持固定网格、稳态的 Data-only 求解；已有定常或瞬态 CFF Case/Data 可根据其本身设置做仅后处理。脚本不会忽略动态网格、自动网格调整或自定义执行命令再继续求解。若使用自定义 Fluent release、许可、图形驱动或 Linux 集群模块，建议先在目标机用一个短算例检查输出。

## 验证

安装依赖后，在项目根目录执行 `python -m unittest discover -s tests -v`。测试模拟 Fluent 会话，覆盖 Data-only、原文件保护、结果重开、监控匹配、跨机发现和队列。安装 FFmpeg 时也验证真实的 MP4 转换；测试不代替带许可证的 Fluent 求解。


- [v3：Report Files 同 Case 保存、批量设置与服务器升级](REPORTS-V3.md)
