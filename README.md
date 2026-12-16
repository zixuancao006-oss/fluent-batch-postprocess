# Fluent 批处理与后处理

给准备好的 Fluent 算例排队求解并集中保存选定结果。本版默认**仅写新的 `.dat.h5` 和结果清单**，有已启用的 Report File 时也保留原始监控。原始 Case 不改动、不复制；默认不导出动画和完整求解日志。

| 场景 | 入口 |
| --- | --- |
| Windows 桌面或有图形桌面的 Windows 服务器（默认显示 Fluent 求解窗口） | [桌面版说明](desktop/使用说明.md)，双击 `desktop/Start.cmd` |
| Linux 桌面操作 | [桌面版说明](desktop/使用说明.md)，使用 Tk 图形界面 |
| 无人值守 Windows 服务器或 Linux 单节点 | [服务器版说明](server/服务器版使用说明.md)，使用 TOML |

v3.2.1：Windows 图形版求解时默认显示 Fluent 原生窗口。切到 Fluent 看控制台迭代、残差，以及 Case 中已启用的 Report Plots；启动确认框可明确切换前台/后台，运行中可点「显示 Fluent 窗口」。详见 [运行和监控说明](REPORTS-V3.md#v32运行时显示-fluent-窗口)。

## 首次启动

需安装并授权 Ansys Fluent，以及 Python 3.11 或更新版本（推荐 3.12）。从项目根目录运行 `py -3 setup_env.py desktop`（Windows）或 `python3 setup_env.py desktop`（Linux）；部署服务器版时将 `desktop` 换为 `server`。工具自动找本机 Fluent，也可手动指定程序或设置 `FLUENT_EXE`。不用复制旧电脑的虚拟环境。动画转换 MP4 需要系统 PATH 上的 FFmpeg；保存原生动画文件不需要 FFmpeg。

## 算完后怎么打开？

默认在原始 Case 同级的 `Fluent_Results/` 生成：

```text
Fluent_Results/
├── run-a-iter500.dat.h5
└── run-a-iter500-run/
    ├── run.json
    ├── monitors/        # Case 中已启用且本次实际写出的 Report Files
    ├── animations/      # 选择保存且本次实际生成的 Fluent 动画
    └── solver.trn       # 选择保留完整求解日志时
```

桌面版点「打开结果清单」选择 `run.json`，自动找到原 Case 并验证指纹，再配上 Data。如移到另一台电脑，保留相对目录结构，或在界面中选择移过去的**同一个** Case。也可直接在 Fluent 依次 **File → Read → Case**（原始 Case）、**File → Read → Data**（本次结果）。外置的 FGM/PDF 表应一同保存。若 Case 只设了 Report Plot，或没有预设 Solution Animation，最终 Data 不能补出历史监控或动画。

仅支持固定网格、稳态的 Data-only 求解；已有定常或瞬态 CFF Case/Data 可根据其本身设置做仅后处理。脚本不会忽略动态网格、自动网格调整或自定义执行命令再继续求解。若使用自定义 Fluent release、许可、图形驱动或 Linux 集群模块，建议先在目标机用一个短算例检查输出。

## 验证

安装依赖后，在项目根目录执行 `python -m unittest discover -s tests -v`。测试模拟 Fluent 会话，覆盖 Data-only、原文件保护、结果重开、监控匹配、跨机发现和队列。安装 FFmpeg 时也验证真实的 MP4 转换；测试不代替带许可证的 Fluent 求解。


- [v3：Report Files 同 Case 保存、批量设置与服务器升级](REPORTS-V3.md)
