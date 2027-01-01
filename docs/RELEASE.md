# 发布与打包（GitHub Actions）

本文档说明自动化打包 / 发布流程，以及**在 GitHub 仓库上需要做的一次性配置**。

> 发布工作流**只负责打包与发布**，不运行测试；lint 与快速测试由
> `.github/workflows/ci.yml` 在 PR / push 时执行。
> 本地也可用 `pre-commit install` 与 `pytest` 把关。
>
> 构建依赖与 PyInstaller / build 工具按 `requirements-release.txt`（含 SHA256 哈希）安装；
> exe 在发布前会做 `--version` 与 offscreen GUI 启动冒烟，发布后会下载线上附件重算哈希校验。

---

## 1. 工作流做了什么

文件：`.github/workflows/release.yml`

**全部作业都跑在 `windows-latest` 上**——本项目只发布 Windows 产物，不在 Ubuntu / Linux 上打包，
也不产出任何 Linux 制品（无容器镜像、无 `ubuntu-latest`）。

| 作业 | 运行环境 | 产物 | 触发条件 |
|---|---|---|---|
| `windows-exe` | `windows-latest` | 单文件 `exe` + `.sha256`（含启动冒烟） | 标签 `v*` / 手动 |
| `python-dist` | `windows-latest` | `*.whl`、`*.tar.gz`、`SHA256SUMS.txt`（纯 Python，跨平台） | 标签 `v*` / 手动 |
| `release` | `windows-latest` | 校验 5 个本地产物后创建/更新 **GitHub Release**，并下载线上附件复核哈希 | 仅标签 `v*` |

> **附件名说明**：`gh` 会把非 ASCII 附件名改写成 `default.<ext>`（实测复现），
> 因此发布用的 exe 统一命名为 **`UniversalTableSplitter.exe`**（并附同名 `.sha256`）。
> exe **内部**的产品名与版本资源仍是「通用表格分割器」，本地 `packaging\build.bat`
> 也照旧输出 `表格分割器.exe` —— 只有上传到 Release 的文件名是 ASCII。

打包用的是仓库里的 `packaging/table_splitter.spec`，与本地 `packaging\build.bat`
是同一份配置：exe 内置 Python 与全部依赖，自带版本资源（属性里能看到版本号）。

供应链约束：

- workflow 中所有 `uses:` 都固定到**完整 commit SHA**（注释标注对应版本），避免 tag 漂移；
- 打包与构建分发均先按 `requirements-release.txt` 做 `--require-hashes` 安装，再用
  `--no-deps --no-build-isolation` 安装/构建本项目，不绕过锁文件；
- 发布前校验本地资产恰好 5 个（exe、exe.sha256、SHA256SUMS.txt、1 个 wheel、1 个 sdist），
  并逐一核对哈希；
- 已存在的 Release 重跑时**只补传缺失附件**，不使用 `--clobber`；创建 Release 使用
  `--verify-tag`，标签不存在时不会误建。

---

## 2. 一次性配置（在 GitHub 网页上操作）

### 2.1 令牌：默认内置 `GITHUB_TOKEN`，失败回退 Secret `Splitter`（可选）

`release` 作业只申请 `contents: write` 权限，默认使用内置的 `GITHUB_TOKEN`；
若创建/更新 Release 失败（例如仓库把默认权限限制为只读），且配置了仓库 Secret
`Splitter`，工作流会自动切换为 `Splitter` 重试，并在日志里打印实际使用的令牌来源。
发布后的线上资产校验也会按同样顺序尝试两个令牌。

**推荐配置（二选一，或两者都做）**

**方式一：放开内置 `GITHUB_TOKEN`（默认首选）**

`https://github.com/StarAsh042/Universal_Table_Splitter/settings/actions`（即
`Settings` → 左侧 `Actions` → `General`）→ 页面靠下的 **Workflow permissions** →
选 `Read and write permissions` → `Save`。

**方式二：配置 Secret `Splitter` 作为回退（组织策略锁死时推荐）**

1. 先生成个人访问令牌（PAT）：

   | 类型 | 地址 | 需要的权限 |
   |---|---|---|
   | Fine-grained（推荐） | <https://github.com/settings/personal-access-tokens> | 仓库访问选本仓库；`Contents` → **Read and write** |
   | Classic | <https://github.com/settings/tokens> | 勾 `public_repo`（公开仓库足够）或 `repo` |

2. 添加仓库 Secret：

   ```
   https://github.com/StarAsh042/Universal_Table_Splitter/settings/secrets/actions
   ```

   `New repository secret` → 名称填 **`Splitter`**（大小写敏感，必须完全一致）→ 值粘贴刚才的令牌 → `Add secret`。
   Secret 内容会被 GitHub 自动打码，不会出现在日志里。

**为什么要配回退**：内置 `GITHUB_TOKEN` 的权限受仓库/组织设置约束，若停留在
`Read repository contents and packages permissions`，`release` 作业会报
`403 Resource not accessible by integration`；PAT 不受该设置约束，可作为回退。

> 找不到 `Workflow permissions` 时按顺序排查：
> 1. **你没有管理员权限**——`Settings` 标签只对 admin 可见。
> 2. **进了组织设置而不是仓库设置**——地址必须是 `github.com/<用户>/<仓库>/settings/actions`。
> 3. **被组织 / 企业策略接管**——选项被强制选中且「宽松」项变灰，需 org owner 在组织层放开；
>    这种情况直接配置 §2.1 的 `Splitter` 回退令牌即可绕开。
> 4. **新版设置页需要滚动**——该区块在页面靠下位置，用 Ctrl+F 搜 `Workflow` 最快。

### 2.2 其它检查项

- `Settings` → `Actions` → `General` → **Allow all actions and reusable workflows**（默认即是）。
- 计费提醒：`windows-latest` 的计费倍率是 2×，本流程每次发布大约消耗 5–10 分钟额度；
  免费额度用尽后发布作业会排队失败。
- 想同时发布到 PyPI / Docker Hub 等其它平台，需要另外新增作业与对应的 Secret（默认未启用）。

---

## 3. 发布一个版本

### 3.1 触发条件（二选一）

**A. 推送标签（推荐，会自动建 Release）**

```bash
# 1) 先把版本号改好（唯一来源）
#    universal_table_splitter/__init__.py  ->  __version__ = "1.1.0"
# 2) 打标签并推送
git tag -a v1.1.0 -m "1.1.0"
git push origin v1.1.0
```

**B. 手动运行**

`Actions` → `Release` → `Run workflow`：

- 在**标签**上手动运行 → 与 A 等价（会创建 Release）
- 在**分支**上手动运行 → 只产出构建物（Artifacts），不创建 Release，适合先试跑
- `draft`：勾选则创建草稿 Release（不公开，确认后再手动发布）

### 3.2 标签与版本号必须一致

`windows-exe` 作业在标签触发时会**校验**标签与包内 `__version__` 是否相同；
不一致会直接失败并提示改哪里，不会出现"Release 上的版本号和 exe 属性里的对不上"。

标签形如 `v1.1.0-rc1` 时只比较 `1.1.0` 部分；不是 `x.y.z` 形式的标签会跳过校验。

### 3.3 发布结果

- Release 页面：<https://github.com/StarAsh042/Universal_Table_Splitter/releases>
- Release 附件：`exe`、`exe.sha256`、`*.whl`、`*.tar.gz`、`SHA256SUMS.txt`
- 发布前会校验 5 个本地附件并做 exe 启动冒烟；发布后会从 Release 下载全部附件重算
  SHA256 与本地比对，名称或内容缺失/不一致都会让作业失败
- 重跑已有 Release 时**只补传缺失附件**，不会覆盖已有附件；需要替换附件时先在网页或
  `gh release delete-asset` 删除对应附件再重跑
- 每次运行的构建物：`Actions` → 选中那次运行 → 底部 `Artifacts`（保留 30 天）

### 3.4 撤回

- 删除 Release：网页上删除，或 `gh release delete v1.1.0`
- 删除标签：`git push --delete origin v1.1.0`（本地 `git tag -d v1.1.0`）

---

## 4. 本地等价操作（不依赖 CI）

```bat
packaging\build.bat                 :: 单文件 exe，输出到 packaging\output\dist
packaging\build.bat -o D:\发布       :: 自定义输出目录
packaging\build.bat -i assets\app.ico -n 表格分割器
```

```bash
python -m build                     # 本地打 wheel / sdist
```

> 发布锁文件 `requirements-release.txt` 由 `requirements-release.in` 生成（命令见该文件顶部
> 注释，使用 pip-tools 的 `compile --generate-hashes --allow-unsafe`）。升级 PyInstaller / build
> 或运行时依赖时，必须重新生成并提交锁文件；本地 `packaging\build.bat` 安装 PyInstaller 也固定为
> `6.22.3`。

> 打包配置显式设置 `upx=False`：不要求构建机安装 UPX，避免压缩导致的杀软误报与不可复现产物。
> 如确需启用 UPX，应单独评估并在发布说明中记录。

---

## 5. 常见问题

| 现象 | 原因与处理 |
|---|---|
| `403 Resource not accessible by integration` | 内置 `GITHUB_TOKEN` 没拿到写权限：按 §2.1 放开 `Workflow permissions`，或配置 `Splitter` 回退；若两者都失败，确认 Secret `Splitter` 的权限（classic 需 `repo`／fine-grained 需 `Contents: Read and write`）与有效期 |
| 日志显示 `使用令牌来源：GITHUB_TOKEN` | 默认行为，说明内置令牌可用；只有发布失败时才会回退到 `Splitter` 并打印回退日志 |
| 日志显示 `回退到 Secret Splitter` | 内置令牌权限不足，已用回退令牌成功；建议仍按 §2.1 放开内置权限，或确认 PAT 有效期 |
| 发布资产校验失败 | 检查作业日志列出的缺失/不一致文件名；本地附件必须恰好 5 个且哈希一致。若为已有 Release 残留旧附件，先删除对应附件再重跑（工作流不会用 `--clobber` 覆盖） |
| 找不到 `Workflow permissions` | 见 §2.1 的四条排查；也可以不改它，直接配 `Splitter` 令牌绕开 |
| 版本校验失败 | 标签与 `__version__` 不一致，先改版本号再重新打标签 |
| 手动运行没有产出 Release | 在分支上运行只出 Artifacts；请在标签上运行或直接推标签 |
| exe 在别人机器上被杀软拦截 | PyInstaller 单文件 exe 的常见误报，发布时附上 `.sha256` 便于核对 |
