# pto-external-tools

为 PTO Center 管理外部命令行工具。每个工具独立跟随上游发版，共用本仓库的一把 Ed25519 发布密钥。

| Center 工具 ID | 官方来源 | 刷新策略 | 版本盘点入口 |
| --- | --- | --- | --- |
| `codex-cli` | npm `@openai/codex` | 每 6 小时 | `codex --version` |
| `claude-code` | npm `@anthropic-ai/claude-code` | 每 6 小时 | `claude --version` |
| `antigravity` | Google Antigravity CLI 平台清单 | 每 6 小时 | `agy --version` |
| `fish` | GitHub `fish-shell/fish-shell` | 手动 | `fish --version` |
| `tmux` | GitHub `tmux/tmux-builds` 官方静态包 | 手动 | `tmux -V` |
| `netbird` | GitHub `netbirdio/netbird` 官方 Linux RPM | 手动 | `netbird version` 和 `netbird status --json` |
| `herdr` | GitHub `herdrdev/herdr` | 手动 | `herdr --version` |
| `miniconda` | Anaconda 的 Miniconda3 Linux 安装器，Python 3.13 系列 | 手动 | `conda --version` 及安装器构建记录 |

## 刷新工具

在 GitHub Actions 打开 **Publish signed external tools → Run workflow**，选择 `main`。可以勾选任意组合，例如同时选 `tmux` 和 `netbird`，也可以勾「刷新全部工具」检查全部八个工具。选择单个工具时可填写上游版本，例如 tmux 的 `3.7c` 或 Miniconda 的 `26.9.4-1`。留空表示检查最新稳定版。Antigravity 的平台清单只提供当前版本，历史回退使用已经归档的清单。

定时任务在北京时间 02:17、08:17、14:17、20:17 检查三个高频工具。首次接入、发现上游新版本或需要补发打包修订时，流水线会运行双架构验证并发布。全量刷新也可以从命令行触发。

```sh
gh workflow run publish.yml --ref main -f all=true
```

## 在 Center 接入

1. 使用含「与此仓库明确登记的工具共用密钥」选项的 Center。进入「工具与配置 → 工具发布密钥 → 接入工具」，填写 `codex-cli` 和 `pypto-tools/pto-external-tools`，勾选共用密钥，选择「登记已有公钥」并粘贴本仓库的公开密钥。[查看 release.pub](publisher/release.pub)
2. 按需登记其余工具 ID，使用「沿用此公钥」。分别点击「验证 GitHub 发布」，也可以等待 15 分钟的自动检查。每条记录跟踪 `catalog/<工具ID>.json`。
3. 在「工具与配置」选择工具和发布包，点击「管理授权」，核对工具、仓库、发布者和维护程序的 SHA-256 指纹。相同工具、仓库、发布者和程序指纹可沿用此前批准的分组。维护代码改变后，新指纹需要审核一次。
4. 在同一行勾选维护程序和所需动作，再保存授权。安装、更新、回退和接管分别授权。保留两个授权入口的 Center 需依次使用「审核维护程序」和「设置 root 动作授权」。节点至少属于一个同时获准执行该程序和该动作的分组，才能执行相应操作。选择一台或多台节点，预览后发布，或在新机安装工作流中使用该包。
5. 回退时选择已登记的较低软件版本并下发 `rollback`。缺少旧版本时，可上传该 Release 的签名 JSON，或用仓库、完整提交 SHA 和对应的 `releases/<工具ID>/vX.Y.Z+pto.N.json` 导入。[工具发行包](https://github.com/pypto-tools/pto-external-tools/releases)

## 节点准备

节点使用 Linux amd64 / arm64、glibc、systemd、Python 3.9+，并接入支持 `signed-maintenance` 的 Agent 和 root 执行器。已有 v0.4.0 节点先从网页更新平台组件。机器级安装目录 `/usr/local` 及用于切换程序的子目录须归 root 所有，组和其他用户无写权限。执行器会创建缺少的子目录。Codex npm 入口还需要系统 PATH 中的现代 Node.js。节点通过该机配置的更新代理或直接用 HTTPS 访问所选工具的分发源，包括 npm、GitHub Release 及其附件域名、Google Cloud Storage 或 `repo.anaconda.com`。

每个新包内含维护程序和固定上游下载摘要。节点执行器核验 Center 任务、发布签名、对应程序指纹和动作授权后，运行该包的维护程序。普通 Agent 负责盘点、环境检查及安装后的版本验收。在「主机详情 → 更新代理」保存该节点的代理后，安装、更新和回退都会使用它。同一工作流中的各节点分别使用自己的配置。

包版本形如 `v0.172.0+pto.1`，节点上报软件实际版本 `v0.172.0`。第一次刷新会为当前和可用的上一软件版本生成带维护程序的签名包。此后仅更新上游软件且维护代码相同时，Center 沿用已批准的程序指纹。若同一软件版本的维护程序字节改变，刷新会自动生成下一打包修订，例如 `v0.172.0+pto.2`。重复刷新复用现有修订，旧签名包和附件保留原字节。仍选择历史 `native-maintenance` 包的主机可继续使用旧的 `scripts/install-node.py` 流程。

| 动作 | 节点行为 |
| --- | --- |
| `probe` | 以低权限读取机器级入口。返回缺失、已安装或无法判断，以及版本与可用动作。 |
| `install` | 仅在约定的机器级入口缺失时安装。Center 展示环境检查、安装、验证三个阶段。 |
| `update` | 选择已登记的较高版本，按签名清单校验平台所需文件，再切换软件目录或执行限定的 DNF 事务。 |
| `rollback` | 按旧版本签名清单重新下载并校验，用相同方式切换。回退同样需要访问对应上游。 |

原生二进制使用 `/usr/local/lib/pto-external-tools/<工具ID>`，通过 `/usr/local/bin` 暴露命令。npm 工具的机器级受管布局是 `/usr/local/lib/node_modules/@scope/package` 和指向它的 `/usr/local/bin/<命令>`。未明确支持的布局只提供盘点。各用户的 nvm、个人目录安装和登录凭据由用户自行管理。CLI 的「运行版本」表示本次新启动的命令实际输出的版本。NetBird 单独核实守护进程版本。

## 接管已有安装

接管策略见 [Claude Code](tools/claude-code/adoption.json)、[Antigravity](tools/antigravity/adoption.json)、[tmux](tools/tmux/adoption.json) 和 [NetBird](tools/netbird/adoption.json)。需要 v0.6.0 或更新的 Center、Agent、执行器和含两个自定义动作的外部工具包。历史包保留原来的能力。没有接管按钮时先核对所选打包修订。

1. 在 Center 的「工具与配置」选择新包，选一台或多台主机，发布「接管检查」。检查只盘点来源、版本、目录、能力和进程占用。备份下载、可信签名验证和最终的事务检查在执行器内进行。
2. 逐机核对主机详情工具表。缺少工具可以首次安装。出现多入口、非受信任目录、依赖冲突或未知来源时，先处理具体原因。不会覆盖系统包管理器拥有的文件。
3. 管理员在同一节点分组批准维护程序指纹和 `custom.adopt` 动作，预览原安装及接管方式，确认后发布。接管、更新、回退的授权相互独立。下发后在「发布记录」看结果。先验证一台非关键节点，尤其是承载管理网络的 NetBird。

### Claude Code 和 Antigravity 的独立程序

| 工具 | 机器级入口 | 受管链接目标 |
| --- | --- | --- |
| Claude Code | `/usr/local/bin/claude` | `/usr/local/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe` |
| Antigravity | `/usr/local/bin/agy` | `/usr/local/lib/pto-external-tools/antigravity/bin/agy` |

标准链接、软件包记录和实测版本一致时直接使用更新或回退。入口缺失且没有残留软件目录时使用首次安装。入口是独立的 Linux 二进制文件时，选择同版或更高软件版本，先发布「接管检查」，再预览并发布「接管并迁移」。跨版本迁移一次完成接管和版本切换。

- 入口及受管父目录须归 root 所有，组和其他用户不可写。独立程序须允许普通用户执行，不得设置 setuid 或 setgid。需要本机的 RPM 或 dpkg 数据库明确确认文件不属于系统包。检测到重复入口、用户目录链接、启动脚本、未知软件目录或归属不明时，查看「接管受阻」的原因，避免覆盖已有安装。
- Debian 和 Ubuntu 主机上，若存在有效的 dpkg 状态文件且系统 RPM 数据目录为空或不存在，只用 `dpkg-query` 核对归属，忽略辅助 `rpm` 工具的用户私有库。两套系统数据库并存或查询失败时会阻止接管。
- 预览绑定路径、版本、文件身份和 SHA-256。执行器重新检查原件，在独立目录准备签名清单指定的软件，低权限读回版本。独立程序正被使用时，会等待空闲后重新检查。下载期间文件发生变化时会停止。
- 切换保留命令路径，原文件通过 Linux 原子交换保存在 `/usr/local/bin/.pto-backups/<命令>-<原文件摘要>-<任务ID>`，只有 root 可以进入该目录。新入口验收失败会尝试恢复原件。无法确认恢复或发现第三方改动时报告「待核对」，保留备份和暂存目录。请先核对任务、入口和备份，避免直接重复迁移。
- 接管后的普通回退使用已登记的旧版本签名包。原件备份用于故障恢复。程序不会更改用户的登录凭据、个人安装或系统包数据库。

### tmux 从 RPM 迁移到受管二进制

例如 openEuler ARM64 上的 `tmux-3.3a-2.oe2303.aarch64` 可选择已登记的 `v3.8.0` 软件版本，点「接管并迁移」。需要 DNF 4、系统 Python 的 `dnf` 模块、`dnf download`、`rpmkeys`、可提供已装版本的仓库与已信任的签名密钥。执行前先检查登录环境和脚本是否使用绝对路径 `/usr/bin/tmux`。脚本需改用新入口，已有 shell 可能需要 `hash -r`。

- Agent 统计全机可见的 tmux 服务端和客户端，包括已经分离的会话。存在占用时自动等待，执行器切换前也会复查。不会断开会话、结束进程或读取用户会话内容。「发布记录」可取消等待。空闲后自动继续，等待不需要重复发布。
- 执行器在最后一次检查和切换期间以写方式打开旧程序，不截断或写入内容。Linux 上，旧程序正在运行时，执行器改为等待。执行器先取得文件描述符时，用户在此窗口启动同一个旧程序可能看到 `Text file busy`，稍后重试即可。保护范围是本次切换的可执行文件，其他路径下独立安装的副本不受此保护。
- 执行器先下载并核验精确匹配的原版 RPM，将其保存在 `/var/lib/pto-external-tools/backups/`，再验证上游包摘要及候选程序版本。模拟卸载和真实事务都必须只涉及该工具。普通 DNF 更新将单项排除 `tmux`。
- 原 RPM 由 DNF 移除，再创建 `/usr/local/bin/tmux` 指向 `/usr/local/lib/pto-external-tools/tmux/bin/tmux`。管理版本通过只读盘点确认。新的维护程序记录二进制摘要，后续更新和回退也会检查占用。正式切换发生异常时尝试恢复原 RPM 和本次修改的 DNF 设置。
- 成功迁移后的「回退版本」在已登记的 PTO 软件版本间切换。恢复系统发行版的安装布局需要单独的退出管理操作，目前没有自动退出按钮。

### NetBird 客户端原地接管

只支持由 NetBird 官方 RPM 提供的 `/usr/bin/netbird`，需要 DNF 4 和 systemd。现有 `netbird-0.75.0-1.aarch64` 可以用携带较新版本的签名包执行「原地接管」。该动作核实 RPM 和程序、守护进程版本、管理连接，在 `/var/lib/pto-external-tools/netbird.json` 保存受管记录，保留当前版本、登录和服务。只在 `/etc/dnf/dnf.conf` 的 `[main]` 段添加此包的排除项。新装不收集或下发 NetBird 登录凭据。

更新或回退需要另行选择已登记的版本。执行器先在本地准备原版 RPM 和目标 RPM，核对官方来源、架构、摘要和系统信任的 RPM 签名。首次安装、更新和回退都会在事务前把核验过的目标 RPM 保存在 `/var/lib/pto-external-tools/backups/`，后续按版本复用并再次核验。已接管的旧版本没有备份时，首次切换仍需从 DNF 仓库下载原版 RPM。只允许一个包的本地事务，不能引入其他依赖变更。

升级可能重启管理网络，请备好独立登录通道。更新后限时核对同一服务实例的守护进程版本和管理连接，失败时使用本地备份尝试恢复。首次安装仅要求服务及版本可用。生产环境先完成节点自己的入网和信任配置。写入接管记录失败时会尝试恢复原记录。首次安装失败后需要同时确认程序入口和 RPM 记录都已移除，无法核实时报告「待核对」。

修改 DNF 排除项时会保留包列表的外层引号和原有模式。遇到列表内部制表符、混合引号等无法安全编辑的配置会停止。请在确认原有排除模式后，使用空格或逗号分隔包名，再次执行接管检查。

两个策略均保留其他软件包的 DNF 更新。单项排除约束常规 DNF 操作，管理员仍可手动绕过。发现原安装变化、排除项被移除或包内容异常时重新盘点。出现「待核对」时用独立登录通道核实安装、服务、备份和 `pto-executor.service` 日志。不能保证在掉电、磁盘故障或软件包脚本损坏时自动恢复。

## 发布与添加工具

tmux 的目录版本以第三段表示上游字母后缀，例如 `3.8` 对应 `v3.8.0`，`3.7c` 对应 `v3.7.3`。Miniconda 的目录版本第三段为上游补丁号乘以 1000 加安装器构建号，例如 `26.9.4-1` 对应 `v26.9.4001`。签名清单保留原始版本。每个 Miniconda 构建使用独立的绝对安装前缀，切换时保留已有 base 和环境。盘点会运行 conda 并核对安装时记录的 CLI 版本，再报告对应的构建版本。

流水线为本次运行固定一个正式平台标签，并在 `packages.json` 记录实际维护程序的 SHA-256 和各软件版本的打包修订。两种架构按这份计划在新节点验证，release 环境复核历史签名和上游输入后使用 `PTO_SIGNING_KEY` 签名，GitHub Release 也读取同一份计划。先发布支持维护程序指纹审批的 Center 正式版，再运行本仓库的发布流程。每个工具和打包修订有独立的 GitHub Release，例如 `codex-cli-v0.172.0+pto.1`。Git 历史目录与 Release 附件保存相同的签名包。发现新版本只登记候选，节点变更由管理员在 Center 下发。

- 发布私钥保存在本仓库的 GitHub `release` 环境，公钥在 `publisher/release.pub`。同一仓库新增工具时，管理员仍要在 Center 明确登记该工具并授权。
- 轮换前，在每个 Center 登记需要保留用来回退的版本。把旧公钥存为 `publisher/retired-<指纹>.pub` 供发布流水线复核历史文件。逐个为工具登记新公钥，同时替换仓库的 `publisher/release.pub` 和 GitHub 环境 Secret，再为新的工具版本发包。Center 继续用原签名验证此前已登记的版本。
- 每个工具的 Center 声明在 `tools/<id>/pto-tool.json`。系统级入口、允许的平台包和安装布局在 `node/adapter.py`、`node/packages.py` 和 `node/native.py` 中。增加工具时明确其官方来源、固定版本格式、预检、验证和回退行为，并配置刷新策略和手动入口。
- 要支持接管，在工具目录增加 `adoption.json`、配对的 `custom.adopt-check` 和 `custom.adopt` 动作。策略只接受代码支持的来源与迁移方式，不接受任意安装命令。`node/cli_adoption.py` 和 `node/cli_maintenance.py` 负责独立程序的检查与切换。`node/adoption.py` 和 `node/managed_maintenance.py` 负责系统包的检查与变更，`node/rpm_provider.py` 核实系统包，`node/netbird.py` 提供官方双架构 RPM 的 `format: 3` 输入和守护进程验收。新策略需分别验证原安装、目标入口、占用、失败恢复和权限，不要把任意 RPM 当作可移除的 CLI。
- `scripts/catalog.py discover` 生成带工具 ID、目录版本和摘要的输入。npm 使用原有的 `format: 1`，原生工具的 `format: 2` 同时记录上游版本和两个架构的下载地址。发布器把该输入作为 PTO 签名包的 payload，与维护程序一起签名。上游更换分发格式或已发布版本的内容时，流水线会报错，原目录保持可用。

## 开发验证

```sh
python3 -B -m unittest discover -s tests -p 'test_*.py'
python3 -B scripts/catalog.py discover --tools codex-cli claude-code --out /tmp/pto-external-plans
python3 -B tests/native_smoke.py /tmp/pto-external-plans codex-cli
python3 -B tests/native_smoke.py /tmp/pto-external-plans claude-code
```

本地 CLI 冒烟测试以普通用户在临时前缀安装并读取真实版本。CI 的 `tests/systemd_smoke.py` 在一次性虚拟机启动真实的 Center、Agent 和执行器，对该工具的一份维护代码只审批一次。存在已归档的上一个软件版本时，还会执行更新和回退，核对 Center 收到的安装阶段和实际运行版本。

NetBird 在两个架构上使用 `tests/netbird_smoke.py`，以临时密钥打包并由 Center 验证，检查真实 RPM 元数据、文件摘要和 CLI 版本。该测试不会安装 VPN 或改变 runner 网络。单元测试在临时目录用模拟 DNF 事务、会话和守护进程验证接管与恢复。真实服务重启、RPM 密钥信任和重连需在有备用通道的试点节点验证。
