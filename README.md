# pto-external-tools

为 PTO Center 管理外部命令行工具。每个工具独立跟随上游发版，共用本仓库的一把 Ed25519 发布密钥。

| Center 工具 ID | 上游 npm 包 | 版本盘点入口 |
| --- | --- | --- |
| `codex-cli` | `@openai/codex` | `/usr/local/bin/codex --version` |
| `claude-code` | `@anthropic-ai/claude-code` | `/usr/local/bin/claude --version` |

## 在 Center 接入

1. 使用含「与此仓库明确登记的工具共用密钥」选项的 Center。进入「工具与配置 → 工具发布密钥 → 接入工具」，填写 `codex-cli` 和 `pypto-tools/pto-external-tools`，勾选共用密钥，选择「登记已有公钥」并粘贴本仓库的公开密钥。[查看 release.pub](publisher/release.pub)
2. 同样登记 `claude-code`，使用「沿用此公钥」。分别点击「验证 GitHub 发布」，也可以等待 15 分钟的自动检查。两条记录各自跟踪 `catalog/<工具ID>.json`。
3. 在指定节点上预置下文的维护单元。Center 管理员为该工具的 `install`、`update`、`rollback` 分别放行目标分组。新节点可在安装工作流中选择已登记的工具和确切版本。
4. 需要回退时，在工具目录选择已登记的旧版本并下发 `rollback`。缺少旧版本时，在 Center 仍登记着该版本签名公钥期间，上传对应 Release 的签名 JSON，或用仓库、完整提交 SHA 和 `releases/<工具ID>/vX.Y.Z.json` 导入。[工具发行包](https://github.com/pypto-tools/pto-external-tools/releases)

## 节点准备

节点使用 Linux amd64 / arm64、glibc、systemd、Python 3.9+、带 root 执行器的 PTO Agent v0.3.0 或兼容版本。Codex npm 入口还需要系统 PATH 中的现代 Node.js。节点需要能以 HTTPS 访问 `registry.npmjs.org`。Center 发送含上游包和平台包 SHA-512 摘要的签名清单，节点按固定版本从 npm 下载。

节点管理员从本仓库选取一个**已审阅的完整提交**，将检出内容放到 root 管理的目录，然后执行一次：

```sh
sudo /usr/bin/python3 -EB /opt/pto-external-tools/scripts/install-node.py
```

脚本安装六个按工具、动作固定的 systemd 维护单元并执行 daemon-reload。每次运行会检查维护目录的所有者和写权限。需要升级维护代码时，审阅新提交后重跑。Agent 的 `probe` 会列出当前主机实际可用的动作。签名包和节点维护代码的接口字段见下文。

| 动作 | 节点行为 |
| --- | --- |
| `probe` | 以低权限读取机器级入口。返回缺失、已安装或无法判断，以及版本与可用动作。 |
| `install` | 仅在约定的机器级入口缺失时安装。Center 展示环境检查、安装、验证三个阶段。 |
| `update` | 选择已登记的较高版本，校验两个 npm 包的签名清单摘要，检查候选入口，再原子切换软件目录。 |
| `rollback` | 按旧版本签名清单重新下载并校验，用相同方式切换。回退同样需要网络访问 npm。 |

机器级受管布局是 `/usr/local/lib/node_modules/@scope/package` 和指向它的 `/usr/local/bin/<命令>`。发现其他机器级布局时只提供盘点。各用户的 nvm、个人目录安装和登录凭据由用户自行管理。这里的「运行版本」表示本次新启动的 CLI 实际输出的版本，已打开的交互会话继续运行原有进程。

## 发布与添加工具

GitHub Actions 的 `Publish signed external tools` 每六小时读取 npm 官方稳定版，也可在 Actions 页手动运行。两个架构的临时主机使用相同版本和摘要，经实际 Center、Agent 和 systemd 执行器验证后，release 环境才可用 `PTO_SIGNING_KEY` 签名。每个工具和版本有独立的 GitHub Release，如 `codex-cli-v0.172.0`。Git 历史目录与 Release 附件保存相同的签名包。发现新版本只登记候选，节点变更由管理员在 Center 下发。

- 发布私钥保存在本仓库的 GitHub `release` 环境，公钥在 `publisher/release.pub`。同一仓库新增工具时，管理员仍要在 Center 明确登记该工具并授权。
- 轮换前，在每个 Center 登记需要保留用来回退的版本。把旧公钥存为 `publisher/retired-<指纹>.pub` 供发布流水线复核历史文件。逐个为工具登记新公钥，同时替换仓库的 `publisher/release.pub` 和 GitHub 环境 Secret，再为新的工具版本发包。Center 继续用原签名验证此前已登记的版本。
- 每个工具的 Center 声明在 `tools/<id>/pto-tool.json`。系统级入口、允许的平台包和安装布局在 `node/adapter.py`、`node/packages.py` 中。增加工具时明确其官方来源、固定版本格式、预检、验证和回退行为，并把它加入兼容性测试矩阵。
- `scripts/catalog.py discover` 生成带 `format`、`tool`、`version` 和 `integrity` 的输入。发布器把该输入作为 PTO 签名包的 payload；节点 root 维护单元逐项核对正式任务和摘要。上游更换分发格式或已发布版本的内容时，流水线会报错，原目录保持可用。

## 开发验证

```sh
python3 -B -m unittest discover -s tests -p 'test_*.py'
python3 -B scripts/catalog.py discover --out /tmp/pto-external-plans
python3 -B tests/native_smoke.py /tmp/pto-external-plans codex-cli
python3 -B tests/native_smoke.py /tmp/pto-external-plans claude-code
```

本地冒烟测试以普通用户在临时前缀安装并读取真实版本。CI 的 `tests/systemd_smoke.py` 在专用的一次性虚拟机上启动实际服务、配置临时分组授权，并核对 Center 最终收到的安装阶段和版本回执。
