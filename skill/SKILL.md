---
name: session-dns
description: 跨 harness 协作入口：向本机其他 Codex / DSH 会话发消息、新建并委派任务、等待完工，也支持用房间、别名、范围核对和里程碑卡片管理多会话协作。
---

# session-dns

用于本机跨 harness 协作：既可直接按原生 ID 向其他 Codex / DSH 会话发消息，也可把同一项目下不同 harness 的会话登记到同一个「房间（group）」，用稳定别名（如 `waystone/lead`、`waystone/backend`）协作并交接进度。

## 常用时机

1. **进入房间 / 切换窗口后查队友**：先跑 `session-dns whoami`（需要实时在线状态加 `--live`），获取自己的绑定身份、本组队友的近况卡片，以及本机其它活跃房间的目录列表。若环境变量同时存在多个会话身份，显式传 `--self HARNESS:ID`。
2. **首次登记当前会话**：`session-dns join <room>/<alias> self --role <角色>`；新建房间用 `session-dns group create <room> --scope <目录>`。不确定已有会话时用只读 `session-dns suggest` 发现候选。要同时发现子代理，加 `--include-subagents`。知道完整 ID 时可直接查找或登记。发现不完整时，仍可使用返回的房间与候选。即使候选为空，也要先查看警告再判断是否需要新建。
3. **开工前防发错对话**：当请求涉及具体文件/目录，或疑似属于另一个项目时，先跑 `session-dns check-scope --path <路径> --json`（仅提到项目名时用 `--text <文本>`）。仅 `verdict == "match"` 时直接执行；若是 `outside_scope_known_group` 或其它非匹配结果，先告知用户命中的房间与队友，确认后再动手。
4. **里程碑签到（轻记忆）**：完成阶段目标或准备交接前，运行 `session-dns checkin "<一句话近况>" [--handoff "<下一步交接>"]`，刷新卡片供队友直接查看。
5. **跨会话协作**：
   - 在房间内拉起新 Codex、DSH 或 AGY 专家会话：`session-dns spawn <room>/<alias> [--harness codex|dsh|agy] --role <角色> --cwd <目录> [--model <模型> --effort <档位>] --task-file <文件> [--wait]`（`--harness` 默认 `codex`）。
   - 读队友近况：`session-dns read <room>/<alias> --last 3`；要了解它的主要工作，先 `--outline` 看每条消息的序号和摘要，再 `--first 2`（原始请求）或 `--from <序号> --count N` 读指定段落，`--pages K` 一次取多页。Claude Code 会话可用 `--compactions` 只列各次压缩的摘要，`--from <序号>` 读其中一份，是长会话最快的概览。页被截断时末行是 `Next: session-dns read …`，原样运行即得下一页；其他机器上的会话写成 `<机器>:<引用>`。全组搜索用 `session-dns search @<room> "<关键词>"`。工具调用和子代理只在 `session-view` 里看（Codex、DSH、Kimi、AGY）。
   - 队尾排队派活（绝不半路 `steer`）：`session-dns send <room>/<alias> --task-file <文件> --idempotency-key <键> [--wait]`。一次性联系可用 `session-dns send codex:<UUID> --task <文本>` 或 `session-dns send dsh:<ID> --task-file <文件>`，无须建房。已登记的 ID 仍受房间校验，跨组发送需显式加 `--cross-group`。
   - 等待一个或多个队友完工（适合放后台自动唤醒，无需手动定时轮询）：`session-dns wait <room>/<alias> [...] [--all|--any] [--timeout 1800]`，或直接 `session-dns wait @<room>` 等待房间内其他所有活跃队友。不能探测的会话（如 Claude Code）在 Herdr / Orca 中显示时同样可等；结果里 `"observed": false` 表示目标从未被看到运行就报告 `offline`，它可能仍在终端里工作。
   - 收信与回复：看到 `[session-dns] N new message(s) ...` 提示行时运行 `session-dns check`，按每条信件附带的命令用 `session-dns reply <ID> '<回复>'` 作答。`session-dns inbox` 只列信件不标已读，`--sent` 看自己发出的信件和投递状态。长消息或目标不能排队时，`send` 会自动改为存信加提示（`--form wake`）。提示已送达但对方未读时不重复提示，需要时用 `session-dns nudge <目标>` 补发。不需要对方处理的近况用 `--kind note`：便条从不提示、从不开启回合，只在对方下次 `check` 时读到；需要回答用 `--kind question`。不在 Herdr / Orca 中的 Claude Code 会话可在 `settings.json` 的 `"hooks"` 下加一个 Stop hook 收到提示：`"Stop": [{"hooks": [{"type": "command", "timeout": 10, "command": "command -v session-dns >/dev/null 2>&1 && session-dns hook claude-stop || true"}]}]`。给这类会话发信后回执写 `stored; the recipient reads it at its next turn end or check`：对方回合结束或 `check` 时读到，不必另行提醒。
   - 完工汇报：被 `spawn` 拉起的会话完成后运行 `session-dns report --done '<摘要>' [--handoff '<交接>']`，失败时用 `--failed`，信件发给最新一条任务或问题的发件人（拉起之后没有别人派活时就是拉起者），找不到时用 `session-dns inbox` 查看谁来过信或加 `--to <目标>`。收到的任务开头若有 `[session-dns] task <ID> from …` 一行，按它给出的命令回复或汇报。`session-dns check` 末尾说明信件来自本机注册库（和已登记的机器），`reply` 不离开这些机器。拉起者用 `session-dns tree` 查看谁拉起了谁、各会话显示在哪个前端窗格和未读数，`session-dns tree --watch` 持续刷新，按 Ctrl-C 结束。`spawn` 在调用者有身份时默认 `--notify`，`send --notify` 需显式开启，`reply` 回答自己拉起的会话的问题或汇报时默认开启（`--no-notify` 关闭）：子会话停下却未汇报时，发件人会收到一封 `settled` 信件，写明消息是否仍未读；无法观察时收到一封说明不会再有停下通知的信，目标停在审批或问题时收到一次提醒。session-dns 开启的 Codex 回合正常结束后，线程会被标为已读，主人自己开启的、失败的或仍在等待的回合保持未读；`session-dns mark-read <目标>` 可手动补标，`SESSION_DNS_MARK_READ=0` 全部关闭。
   - 其他机器：`session-dns machine add <名称> --ssh <ssh 目的地>` 登记后，用 `session-dns send <名称>:<room>/<alias> --task-file <文件>` 派活，回信由后台跟进或 `session-dns sync` 取回，`session-dns on <名称> -- tree` 只读查看。对方会话用 `report --to <你的主机名>:<harness>:<ID>` 或 `reply` 回复你。
   - 保持房间精简：一次性排查或独立审查验收完工后，用 `session-dns leave <room>/<alias>` 退房；临时专题房间结束后用 `session-dns group archive <room>` 归档（均只移出活跃名单，不删底层对话日志）。

Codex 创建时省略 `--model`、`--effort` 就沿用本机配置。显式选择时，`gpt-6.1-terra` 适合看图、界面操作和轻量任务，`gpt-6.2-sol` 适合常规实现与调查，`gpt-6.3-astra` 适合复杂实现和根因追查。

使用默认 socket 时，bridge 可自动启动受管 daemon；daemon 比 Codex CLI 旧而导致 bridge 调用失败时，`session-dns` 会在没有回合运行时更新 daemon 并重试一次，无法自动修复时错误信息会给出原因和手动命令。设置了 `SESSION_DNS_CODEX_SOCKET` 时，创建 Codex 会话或投递前要确认该 socket 上的 App Server 已在监听。启用 Desktop 队列的部署中，未加载的 Desktop 会话由 Desktop 消费队列。DSH 需要本机 Desktop 或 Web 宿主的插件在线。Codex、DSH 和 AGY 支持新建和投递。AGY 经本机 `agy` CLI 建会话和续接回合，会话正被另一个 agy 进程打开时投递返回 `target_busy`。Kimi 可登记和查阅历史。Claude Code 会话（`claude:<UUID>`）可登记进房、签到和查阅主对话文本，不能排队接收全文、被 `spawn` 创建或被 `wait` 等待。会话显示在 Herdr 或 Orca 前端里时，session-dns 可以在 agent 空闲时向终端键入一行信件提示；经 Claude Code 自己的收件 socket 送达（未公开接口）默认关闭，须在 `SESSION_DNS_HOSTS` 写明 `claude-inbox`，且接收会话的设置接受来自其他会话的消息；对方忙时信件先存着，后台唤醒进程等它空闲再提示一次。`SESSION_DNS_HOSTS=` 停用前端宿主。超时或确认状态不明时，先用 `dispatches` 和 `read` 核对。

- 参数、示例与退出码见 [命令速查](references/commands.md)。
- 模型档位、队列回执、等待和故障恢复见 [投递语义](references/semantics.md)。
