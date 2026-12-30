# 参与贡献 (Contributing)

欢迎为 **DaFeiYu-Box** 提交 Bug 反馈、文档改进、插件适配或代码 PR！

## 本地开发环境

1. 克隆仓库并安装隔离环境（默认国内清华源，海外加 `-GlobalPyPI`）：
   ```powershell
   .\install.ps1
   ```
2. **立即安装本地防泄露 Git 钩子**（强烈建议）：
   ```powershell
   runtime\python\Scripts\python.exe engine\scripts\dfy_box.py install-hooks
   ```
   安装后每次 `git commit` 前都会自动对暂存区运行 `privacy_guard.py --mode staged`，防止误提交密钥、个人路径、数据库或编码错误。

## 编码与安全铁律

| 文件类型 | 编码要求 | 说明 |
|---|---|---|
| `.ps1` | **UTF-8 WITH BOM** | 兼容 Windows PowerShell 5.1 中文解析 |
| `.py` / `.js` / `.mjs` / `.md` / `.yaml` / `.yml` / `.html` / `.css` / `.toml` | **UTF-8 无 BOM** | 防止解析器与工具链异常 |
| `userdata/`、`runtime/`、`dist/`、`*.db`、`secrets.env` | **严禁入库** | 全部已加入 `.gitignore` 并由 `privacy_guard` 强制阻断 |

## 提交前必跑验证

```powershell
# 1. 隐私、密钥、硬编码路径与编码门禁
runtime\python\Scripts\python.exe engine\scripts\privacy_guard.py --mode repo

# 2. 全量单元与集成测试
$env:PYTHONPATH = "."
runtime\python\Scripts\python.exe -m unittest discover -s tests -v

# 3. 验证便携发行包构建（含发布态隐私扫描）
runtime\python\Scripts\python.exe engine\scripts\build_release.py
```

## 分支与提交规范

- 建议从 `main` 切出特性/修复分支（如 `feat/xxx`、`fix/xxx`、`docs/xxx`）。
- 一次 PR 聚焦一个清晰主题；改动行为或配置 Schema 时请同步更新对应单测与 `docs/` 文档。
- 涉及上游 vendored 插件改动时，请保留原作者版权与 `LICENSE` 文件，遵循 **AGPL-3.0** 开源合规要求（详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。
