# pto-external-tools

为 PTO Center 管理外部命令行工具。每个工具独立跟随上游发版，共用本仓库的一把 Ed25519 发布密钥。

| Center 工具 ID | 官方来源 | 刷新策略 | 版本盘点入口 |
| --- | --- | --- | --- |
| `codex-cli` | npm `@openai/codex` | 每 6 小时 | `codex --version` |
| `claude-code` | npm `@anthropic-ai/claude-code` | 每 6 小时 | `claude --version` |
| `antigravity` | Google Antigravity CLI 平台清单 | 每 6 小时 | `agy --version` |
| `fish` | GitHub `fish-shell/fish-shell` | 手动 | `fish --version` |
| `tmux` | GitHub `tmux/tmux-builds` 官方静态包 | 手动 | `tmux -V` |
| `herdr` | GitHub `herdrdev/herdr` | 手动 | `herdr --version` |
| `miniconda` | Anaconda 的 Miniconda3 Linux 安装器，Python 3.13 系列 | 手动 | `conda --version` 及安装器构建记录 |

## 刷新工具

在 GitHub Actions 打开 **Publish signed external tools → Run workflow**，选择 `main`。可以勾选任意组合，例如同时选 `fish` 和 `tmux`，也可以只勾「刷新全部工具」一次检查七个工具。选择单个工具时可填写上游版本，例如 tmux 的 `3.7c` 或 Miniconda 的 `26.9.4-1`。留空表示检查最新稳定版。Antigravity 的平台清单只提供当前版本，历史回退使用已经归档的清单。

定时任务在北京时间 02:17、08:17、14:17、20:17 检查三个高频工具。每次刷新只为首次接入或发现更高版本的工具运行双架构验证并发布。全量刷新也可以从命令行触发：

```sh
gh workflow run publish.yml --ref main -f all=true
```

## 在 Center 接入

1. 使用含「与此仓库明确登记的工具共用密钥」选项的 Center。进入「工具与配置 → 工具发布密钥 → 接入工具」，填写 `codex-cli` 和 `pypto-tools/pto-external-tools`，勾选共用密钥，选择「登记已有公钥」并粘贴本仓库的公开密钥。[查看 release.pub](publisher/release.pub)
2. 按需登记其余工具 ID，使用「沿用此公钥」。分别点击「验证 GitHub 发布」，也可以等待 15 分钟的自动检查。每条记录跟踪 `catalog/<工具ID>.json`。
3. 在指定节点上预置下文的维护单元。Center 管理员为该工具的 `install`、`update`、`rollback` 分别放行目标分组。新节点可在安装工作流中选择已登记的工具和确切版本。
4. 需要回退时，在工具目录选择已登记的旧版本并下发 `rollback`。缺少旧版本时，在 Center 仍登记着该版本签名公钥期间，上传对应 Release 的签名 JSON，或用仓库、完整提交 SHA 和 `releases/<工具ID>/vX.Y.Z.json` 导入。[工具发行包](https://github.com/pypto-tools/pto-external-tools/releases)

## 节点准备

节点使用 Linux amd64 / arm64、glibc、systemd、Python 3.9+、带 root 执行器的 PTO Agent v0.3.0 或兼容版本。Codex npm 入口还需要系统 PATH 中的现代 Node.js。节点需要能以 HTTPS 访问所选工具的分发源，包括 npm、GitHub Release 及其附件域名、Google Cloud Storage 或 `repo.anaconda.com`。节点按 Center 签名清单中固定的版本和平台摘要下载并校验。

节点管理员从本仓库选取一个**已审阅的完整提交**，将检出内容放到 root 管理的目录，然后执行一次：

```sh
sudo /usr/bin/python3 -EB /opt/pto-external-tools/scripts/install-node.py
```

脚本安装 21 个按工具、动作固定的 systemd 维护单元并执行 daemon-reload。每次运行会检查维护目录的所有者和写权限。需要升级维护代码时，审阅新提交后重跑。Agent 的 `probe` 会列出当前主机实际可用的动作。签名包和节点维护代码的接口字段见下文。

| 动作 | 节点行为 |
| --- | --- |
| `probe` | 以低权限读取机器级入口。返回缺失、已安装或无法判断，以及版本与可用动作。 |
| `install` | 仅在约定的机器级入口缺失时安装。Center 展示环境检查、安装、验证三个阶段。 |
| `update` | 选择已登记的较高版本，按签名清单校验平台所需文件，检查候选入口，再原子切换软件目录。 |
| `rollback` | 按旧版本签名清单重新下载并校验，用相同方式切换。回退同样需要访问对应上游。 |

原生工具使用 `/usr/local/lib/pto-external-tools/<工具ID>`，通过 `/usr/local/bin` 暴露命令。npm 工具的机器级受管布局是 `/usr/local/lib/node_modules/@scope/package` 和指向它的 `/usr/local/bin/<命令>`。发现其他机器级布局时只提供盘点。各用户的 nvm、个人目录安装和登录凭据由用户自行管理。这里的「运行版本」表示本次新启动的 CLI 实际输出的版本，已打开的交互会话继续运行原有进程。

## 发布与添加工具

tmux 的目录版本以第三段表示上游字母后缀，例如 `3.8` 对应 `v3.8.0`，`3.7c` 对应 `v3.7.3`。Miniconda 的目录版本第三段为上游补丁号乘以 1000 加安装器构建号，例如 `26.9.4-1` 对应 `v26.9.4001`。签名清单保留原始版本。每个 Miniconda 构建使用独立的绝对安装前缀，切换时保留已有 base 和环境。盘点会运行 conda 并核对安装时记录的 CLI 版本，再报告对应的构建版本。

两个架构的临时主机使用相同版本和摘要，经实际 Center、Agent 和 systemd 执行器验证后，release 环境才可用 `PTO_SIGNING_KEY` 签名。每个工具和版本有独立的 GitHub Release，如 `codex-cli-v0.172.0`。Git 历史目录与 Release 附件保存相同的签名包。发现新版本只登记候选，节点变更由管理员在 Center 下发。

- 发布私钥保存在本仓库的 GitHub `release` 环境，公钥在 `publisher/release.pub`。同一仓库新增工具时，管理员仍要在 Center 明确登记该工具并授权。
- 轮换前，在每个 Center 登记需要保留用来回退的版本。把旧公钥存为 `publisher/retired-<指纹>.pub` 供发布流水线复核历史文件。逐个为工具登记新公钥，同时替换仓库的 `publisher/release.pub` 和 GitHub 环境 Secret，再为新的工具版本发包。Center 继续用原签名验证此前已登记的版本。
- 每个工具的 Center 声明在 `tools/<id>/pto-tool.json`。系统级入口、允许的平台包和安装布局在 `node/adapter.py`、`node/packages.py` 和 `node/native.py` 中。增加工具时明确其官方来源、固定版本格式、预检、验证和回退行为，并配置刷新策略和手动入口。
- `scripts/catalog.py discover` 生成带工具 ID、目录版本和摘要的输入。npm 使用原有的 `format: 1`，原生工具的 `format: 2` 同时记录上游版本和两个架构的下载地址。发布器把该输入作为 PTO 签名包的 payload。节点 root 维护单元逐项核对正式任务和摘要。上游更换分发格式或已发布版本的内容时，流水线会报错，原目录保持可用。

## 开发验证

```sh
python3 -B -m unittest discover -s tests -p 'test_*.py'
python3 -B scripts/catalog.py discover --tools codex-cli claude-code --out /tmp/pto-external-plans
python3 -B tests/native_smoke.py /tmp/pto-external-plans codex-cli
python3 -B tests/native_smoke.py /tmp/pto-external-plans claude-code
```

本地冒烟测试以普通用户在临时前缀安装并读取真实版本。CI 的 `tests/systemd_smoke.py` 在专用的一次性虚拟机上启动实际服务、配置临时分组授权，并核对 Center 最终收到的安装阶段和版本回执。
