# 无界面批处理

面向 Windows 和 Linux 单节点。需本机已安装并可授权启动 Fluent，Python 3.11+（推荐 3.12）。在项目根目录先运行 `py -3 setup_env.py`（Windows）或 `python3 setup_env.py`（Linux）。

## 从文件夹生成队列

Linux 在项目根目录执行以下命令，Windows 可将 `.venv/bin/python` 换成 `.venv\Scripts\python.exe`（也可直接双击 `Start.cmd --menu` 编辑/检查/运行示例配置）。

```sh
.venv/bin/python run.py --doctor
.venv/bin/python run.py --discover-cases ./cases --output ./batch.toml
.venv/bin/python run.py ./batch.toml --check
.venv/bin/python run.py ./batch.toml
```

`--discover-cases` 递归发现原始 Case，写出可审核的相对路径队列，不启动 Fluent，也不擅自选择旧 Data 续算。检查步数、续算 Data、模块和保存项后再运行。也可复制 [config.example.toml](config.example.toml) 手动修改。`--check` 验证输入和队列，不启动求解器，不能验证许可证签出或图形驱动。

## 保存与换机

- 默认在 Case 同目录写入同主名 Data。已有解或归档时另存为 `名称-iter步数.dat.h5`，再冲突追加 `-v2`、`-v3`。步数为本轮推进量。用 `--check` 预览完整路径。显式 `batch.output_root` 或 `jobs.output_folder` 优先，指定 `jobs.output_name` 时严格按名保存。显式重名、队列内重名会阻止运行。续算需指定 `data`，旧版路径仍可用。
- `[batch.outputs]` 可选原生 Report Files、Solution Animation、完整 Transcript。用 `monitor_names` 或 `animation_names` 筛选，`animation_every=0` 沿用 Case 配置。动画必须先在 Case 配置，旧版 Fluent 建议选择已验证过的磁盘输出格式。Linux 无显示环境需用支持的离屏渲染方式或为动画准备显示环境，可以先只算 Data 和监控。
- `run.json` 记录原始 Case 和配套 Data、外置 PDF 表及输出警告。原 Case 未重写，移机请一起带过去。批次级日志的 `summary.json` 和 `events.jsonl` 分别用于看总状态和定位失败。
- 退出码 `0` 表示通过，`3` 表示作业成功但有附加输出警告，`1` 表示运行失败，`2` 表示配置/预检失败，`130` 表示用户中断。依据调度器需要，可以针对 `3` 单独告警。
- Fluent 未自动找到时，配置 `batch.fluent_path` 或环境变量 `FLUENT_EXE`，不要把别的机器的绝对路径复制进配置。若用 Slurm，请在目标节点内执行预检，本工具默认按进程可用核数安排并行，不跨节点。
