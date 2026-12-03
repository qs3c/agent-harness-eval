# 公共平台与用户数据隔离

公共源码仓库只保存测评平台代码、内置 Agent 配方（DSH、OpenCode、Hermes、Codex）以及通用只读基线模板（随包发布于 `src/agent_harness_eval/builtin_assets/`）。个人被测 Agent、模型凭据、测试计划、测试记录、运行日志、RSI 诊断档案和复核记录均属于用户数据，**不存储在平台源码仓库中**。

## 目录分离规范

- **平台源码目录（只读）**：仅包含平台源码与随包分发的通用内置模板/冒烟任务。
- **用户数据目录 `DATA_DIR`（读写）**：
  - 配置方式（全平台显式配置，避免静默占满系统盘 / Windows C 盘）：
    - 优先级：`--data-dir`（兼容别名 `--root`） > 环境变量 `AHE_DATA_DIR` > 全局配置文件 `config.json`（Linux/macOS 为 `~/.config/agent-harness-eval/config.json`，Windows 为 `%APPDATA%\agent-harness-eval\config.json`）。
    - 首次使用 CLI 前，先执行 `agent-harness-eval config set-data-dir <大容量磁盘路径>`（如 `/data/agent-harness-eval` 或 `D:\ahe-data`）；也可在 Web 控制台的「使用引导」第一步或侧边栏「存储设置」页面查看磁盘剩余空间并修改保存位置。
  - 存放内容：`.workspace/`（Agent 源与 Release、计划索引）、`.console/`（运行台账、模型池与 API Key、日志、轨迹复核）、`artifacts/`（实验产物与证据）、`.rsi/` 与 `rsi-profiles/`（RSI 档案与目标配置）、`experiments/`（用户自定义测试计划）、`datasets/`（下载的数据集）。
  - 模板加载：控制台自动合并读取只读内置模板与 `DATA_DIR/experiments/` 下的用户模板（同名时用户模板优先）。
- **主机共享缓存 `CACHE_DIR`（读写）**：默认 `~/.cache/agent-harness-eval`（可通过 `AHE_CACHE_DIR` 或 `config set-cache-dir` / Web「存储设置」覆盖），存放跨工作区共享的主机资源预算与官方复评队列。
- **源码仓防误写护栏**：CLI 默认禁止将 `DATA_DIR` 指向平台源码仓库内部；仅开发调试时可通过 `--allow-in-repo-data` 显式放行。

## 旧仓库数据迁移

若历史数据仍留在平台源码仓库内，可使用内置迁移命令安全复制到外部 `DATA_DIR`（默认仅预览，不删除源目录）：

```bash
agent-harness-eval migrate-data --from .
agent-harness-eval migrate-data --from . --apply
```

`--apply` 会复制用户数据目录并自动更新新目录 `.console/runs.sqlite3` 中的历史运行路径前缀（不改写任何冻结 `manifest.json` 证据）。核验无误后，再手工清理旧仓库中的遗留数据目录。

## 历史记录与 Git 历史说明

旧实验若引用已移出的专用适配器，不能直接用新平台重跑。应保留匹配的旧版本环境只读查看历史，或由用户提供自己的适配器/标准配方，重新构建 Release 并验收；不要覆盖冻结 manifest 或用新产物冒充原版本。

清理当前工作树不等于清理 Git 历史。已有 commit、远端分支和缓存可能仍含旧材料；公开发布前需另行决定历史迁移或新建干净仓库。这次改动不自动改写历史、推送或部署。
