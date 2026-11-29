# 第 25 讲　任务评测与发布判断

从固定标签 `lesson-25-evaluation-release-20261129` 检出后，在仓库根目录运行。使用 Python 3.12、uv 和 Docker，按 [第 22 讲](22_README.md) 准备两份本地镜像。运行期间不拉取镜像。默认使用可控模型，应用、Docker 操作、SQLite 和独立检查都实际运行。

```bash
uv run --frozen python -m evals.release --trials 2 --demo-regression
```

命令应输出 `blocked` 并以状态码 1 结束。示例只改本次运行目录中的候选源码副本，让应用保存两条恢复决定。基线和候选的恢复请求均返回 200，区别在报告的 `failures.decisions`。去掉 `--demo-regression`，两组都使用本版 Agent，通过时退出码为 0。环境证据不足时退出码为 2。完整报告在命令输出指向的 `runs/.../report.json`。

需要复跑真实模型时配置现有的 `MODEL_API_KEY`、`MODEL_BASE_URL`、`MODEL_NAME`，在命令前加 `HARNESS_RECOVERY_REAL_MODEL=1`。上面的命令把两个开发任务各跑两次，另跑一次跨重启恢复。

```bash
uv run --frozen python -m evals.release --baseline /path/to/baseline --candidate /path/to/candidate --trials 2
```

两个参数接收可信、本地的代码仓库根目录。在同一套已安装的依赖、合成输入和判据下比较两个版本的 `src/repo_agent`。两份代码需要支持同一应用入口和数据契约。命令会运行所选代码，请在隔离的开发环境使用。任务参考在 `evals/release_tasks.json`，每个试次都有独立的 SQLite、输入副本和运行目录。CLI 给出这组任务的发布判断。
