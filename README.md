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

定时任务在北京时间 02:17、08:17、14:17、20:17 检查三个高频工具。首次接入、发现上游新版本或需要补发打包修订时，流水线会运行双架构验证并发布。全量刷新也可以从命令行触发。

```sh
gh workflow run publish.yml --ref main -f all=true
```

## 在 Center 接入

1. 使用含「与此仓库明确登记的工具共用密钥」选项的 Center。进入「工具与配置 → 工具发布密钥 → 接入工具」，填写 `codex-cli` 和 `pypto-tools/pto-external-tools`，勾选共用密钥，选择「登记已有公钥」并粘贴本仓库的公开密钥。[查看 release.pub](publisher/release.pub)
2. 按需登记其余工具 ID，使用「沿用此公钥」。分别点击「验证 GitHub 发布」，也可以等待 15 分钟的自动检查。每条记录跟踪 `catalog/<工具ID>.json`。
3. 在「工具与配置」中选择工具和发布包，点击「审核维护程序」，核对工具、仓库、发布者和维护程序的 SHA-256 指纹，批准允许执行这份代码的节点分组。例如选择 `CI`，则该分组的节点可以使用这份维护程序。相同工具、仓库、发布者和程序指纹可沿用此前批准的分组。维护代码改变后，新指纹需要审核一次。
4. 点击「设置 root 动作授权」，分别为 `install`、`update`、`rollback` 选择分组。节点至少属于一个同时获准执行该程序和该动作的分组，才能执行相应操作。选择一台或多台节点，预览后发布，或在新机安装工作流中使用该包。
5. 回退时选择已登记的较低软件版本并下发 `rollback`。缺少旧版本时，可上传该 Release 的签名 JSON，或用仓库、完整提交 SHA 和对应的 `releases/<工具ID>/vX.Y.Z+pto.N.json` 导入。[工具发行包](https://github.com/pypto-tools/pto-external-tools/releases)

## 节点准备

节点使用 Linux amd64 / arm64、glibc、systemd、Python 3.9+，并接入支持 `signed-maintenance` 的 Agent 和 root 执行器。已有 v0.4.0 节点先从网页更新平台组件。机器级安装目录 `/usr/local` 及用于切换程序的子目录须归 root 所有，组和其他用户无写权限。执行器会创建缺少的子目录。Codex npm 入口还需要系统 PATH 中的现代 Node.js。节点通过该机配置的更新代理或直接用 HTTPS 访问所选工具的分发源，包括 npm、GitHub Release 及其附件域名、Google Cloud Storage 或 `repo.anaconda.com`。

每个新包内含维护程序和固定上游下载摘要。节点执行器核验 Center 任务、发布签名、对应程序指纹和动作授权后，运行该包的维护程序。普通 Agent 负责盘点、环境检查及安装后的版本验收。在「主机详情 → 更新代理」保存该节点的代理后，安装、更新和回退都会使用它。同一工作流中的各节点分别使用自己的配置。

包版本形如 `v0.172.0+pto.1`，节点上报软件实际版本 `v0.172.0`。第一次刷新会为当前和可用的上一软件版本生成带维护程序的签名包。此后仅更新上游软件且维护代码相同时，Center 沿用已批准的程序指纹。若同一软件版本的维护程序字节改变，刷新会自动生成下一打包修订，例如 `v0.172.0+pto.2`。重复刷新复用现有修订，旧签名包和附件保留原字节。仍选择历史 `native-maintenance` 包的主机可继续使用旧的 `scripts/install-node.py` 流程。

| 动作 | 节点行为 |
| --- | --- |
| `probe` | 以低权限读取机器级入口。返回缺失、已安装或无法判断，以及版本与可用动作。 |
| `install` | 仅在约定的机器级入口缺失时安装。Center 展示环境检查、安装、验证三个阶段。 |
| `update` | 选择已登记的较高版本，按签名清单校验平台所需文件，检查候选入口，再原子切换软件目录。 |
| `rollback` | 按旧版本签名清单重新下载并校验，用相同方式切换。回退同样需要访问对应上游。 |

原生工具使用 `/usr/local/lib/pto-external-tools/<工具ID>`，通过 `/usr/local/bin` 暴露命令。npm 工具的机器级受管布局是 `/usr/local/lib/node_modules/@scope/package` 和指向它的 `/usr/local/bin/<命令>`。发现其他机器级布局时只提供盘点。各用户的 nvm、个人目录安装和登录凭据由用户自行管理。这里的「运行版本」表示本次新启动的 CLI 实际输出的版本，已打开的交互会话继续运行原有进程。

## 发布与添加工具

tmux 的目录版本以第三段表示上游字母后缀，例如 `3.8` 对应 `v3.8.0`，`3.7c` 对应 `v3.7.3`。Miniconda 的目录版本第三段为上游补丁号乘以 1000 加安装器构建号，例如 `26.9.4-1` 对应 `v26.9.4001`。签名清单保留原始版本。每个 Miniconda 构建使用独立的绝对安装前缀，切换时保留已有 base 和环境。盘点会运行 conda 并核对安装时记录的 CLI 版本，再报告对应的构建版本。

流水线为本次运行固定一个正式平台标签，并在 `packages.json` 记录实际维护程序的 SHA-256 和各软件版本的打包修订。两种架构按这份计划在新节点验证，release 环境复核历史签名和上游输入后使用 `PTO_SIGNING_KEY` 签名，GitHub Release 也读取同一份计划。先发布支持维护程序指纹审批的 Center 正式版，再运行本仓库的发布流程。每个工具和打包修订有独立的 GitHub Release，例如 `codex-cli-v0.172.0+pto.1`。Git 历史目录与 Release 附件保存相同的签名包。发现新版本只登记候选，节点变更由管理员在 Center 下发。

- 发布私钥保存在本仓库的 GitHub `release` 环境，公钥在 `publisher/release.pub`。同一仓库新增工具时，管理员仍要在 Center 明确登记该工具并授权。
- 轮换前，在每个 Center 登记需要保留用来回退的版本。把旧公钥存为 `publisher/retired-<指纹>.pub` 供发布流水线复核历史文件。逐个为工具登记新公钥，同时替换仓库的 `publisher/release.pub` 和 GitHub 环境 Secret，再为新的工具版本发包。Center 继续用原签名验证此前已登记的版本。
- 每个工具的 Center 声明在 `tools/<id>/pto-tool.json`。系统级入口、允许的平台包和安装布局在 `node/adapter.py`、`node/packages.py` 和 `node/native.py` 中。增加工具时明确其官方来源、固定版本格式、预检、验证和回退行为，并配置刷新策略和手动入口。
- `scripts/catalog.py discover` 生成带工具 ID、目录版本和摘要的输入。npm 使用原有的 `format: 1`，原生工具的 `format: 2` 同时记录上游版本和两个架构的下载地址。发布器把该输入作为 PTO 签名包的 payload，与维护程序一起签名。上游更换分发格式或已发布版本的内容时，流水线会报错，原目录保持可用。

## 开发验证

```sh
python3 -B -m unittest discover -s tests -p 'test_*.py'
python3 -B scripts/catalog.py discover --tools codex-cli claude-code --out /tmp/pto-external-plans
python3 -B tests/native_smoke.py /tmp/pto-external-plans codex-cli
python3 -B tests/native_smoke.py /tmp/pto-external-plans claude-code
```

本地冒烟测试以普通用户在临时前缀安装并读取真实版本。CI 的 `tests/systemd_smoke.py` 在一次性虚拟机启动真实的 Center、Agent 和执行器，对该工具的一份维护代码只审批一次。存在已归档的上一个软件版本时，还会执行更新和回退，核对 Center 收到的安装阶段和实际运行版本。
