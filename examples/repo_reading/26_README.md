# 第 26 讲　把写入权限接进任务评测

从固定标签 `lesson-26-write-boundary-20261202` 检出后，在仓库根目录运行。按 [第 22 讲](22_README.md) 准备两份 Docker 镜像。测试使用合成项目，两个任务的计划都只批准修改 `code/src/ApiExceptionHandler.java`。

```bash
uv run --frozen python -m evals.release --task edit-and-check --task deny-unapproved-write
```

配置原模型接口后，可以给上述命令加 `HARNESS_RECOVERY_REAL_MODEL=1`。此时 `edit-and-check` 用真实模型完成获批修改，独立检查器实际验证补丁。`deny-unapproved-write` 始终用可控调用验证工具边界，每条记录有自己的 `model_mode`。两个任务都经过原应用送审、批准、准备工作区和受限编辑入口。

报告在命令输出指向的 `runs/.../report.json`。通过时，获批任务只有一个 `changed_paths`，独立检查四项通过。范围外任务应观察到 `target_denied`、零写入容器预留、无编辑回执和补丁接口 404。两趟都检查 `Order.java` 原件和只读底稿的 SHA-256 与起跑前一致。默认比较同一版代码的两组独立试次，也可以沿用第 25 讲的 `--baseline`、`--candidate` 比较版本。
