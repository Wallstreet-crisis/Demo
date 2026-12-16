# 信息边境 · DSH 开发交接与执行手册

2026-12-16 · 工作目录 E:\GitClone\Demo · 阶段审查基线 feature/presence-pause @ aa0925b。后续提交以实际 Git 历史为准。

## 先把这段发给 DSH

> 先核对 Git 工作区和后端升级记录，按《设计/13-合约原语复核与后端验收.md》第五节工作。先补三项反例、次日时点和中断恢复测试，再比较现有条款组合。暂不增加合约原语，禁止为某个行业在账本增加专用判断。后端先完成可验证闭环并保留授权查询能力，暂不联调前端。涉及追索、债务成立和违约含义的选择记录待议。用 ifrontier 环境隔离测试、复测和分批本地提交，保留既有修改，不恢复胜利机制。

> 同步参照[14 经济可解释性与演出依据](设计/14-经济可解释性与演出依据.md)第二、八节。先在上述回归中核对成功和失败的证据，分清实付、应付、权属与当时可知范围。只补无法还原的关键关联。结算稳定后再做只读解释验收。不要按产品名添加规则，不接入前端或模型。

一轮验收后可直接续发：

> 复用当前会话。对照上次的验收记录和最新 Git，只读下一项必要文件，继续完成下一个无依赖冲突的任务。每完成一个独立行为就测试并提交。如果发现需要改变玩家权利、经济分配、永久出局或胜负规则，先把争点和最小反例写到待议记录，继续不依赖这个决定的内容。

## 1　项目要让人想玩什么

玩家掌握不对称的信息、资金、权利与关系，面对同一个有截止日期的机会，愿意主动找其他人签一份自己设计的交易。旁人可以抢跑、要求核验、反向报价、买断、对冲、拒绝或背叛。世界结果来自参与者行动和外部约束。结束后每个人应能复述自己知道什么、相信了谁、在哪个时刻还有别的选项。

目标人群喜欢复杂系统、长期经营和历史叙事。第一轮先验证一笔交易能否自然引发谈判。多人需要相互制衡，单人需要有独立利益的 NPC。不要用强制签约任务、固定骗局列表、单纯点按领取收益替代验证。原有可编程合约是一项核心资产，先保证能可靠执行，再扩大语言。

**最高优先级决定**　[出局机制与胜利条件待议](设计/07-出局机制与胜利条件待议.md) 覆盖旧设计稿。仅保留可恢复破产观战和独立观战身份。没有个人获胜、强制退休、末位幸存获胜、时限获胜、资产榜结算、全员破产结算或替代性隐形评分。借款到手不能触发胜利。关闭房间、暂停、剧本机会结束都不能被解释成判胜。旧字段仍可兼容。任何恢复胜负的提案必须先讨论。

**当前顺序**　后端优先。先解决会导致钱凭空消失、被重复支付、时间跳过、秘密公开、旧授权被滥用的问题。然后验证一盘蓝金，再考虑前端扩展、内容规模化、角色美术和局外养成。不要按代码行数评估进度。

## 2　接手时的事实和剩余缺口

| Git 锚点 | 已交付的范围 | 仍需验证或实现 |
|---|---|---|
| d821b85、1edd442、7ab47bd | 公开流按广播版本读取，识别两种事件名，房间 WS 过滤私人新闻，弹窗回查公开正文 | 主体认证、按标的搜索、调试接口、缓存、AI 输入、嵌套事件、旧存档均需逐入口验证 |
| 3f81911 | 前兆分发配额独立于付费压制，初始化不再删链表 | 历史名额无法完整还原。并发扣费、候选池、掉线与重复投递仍需检查 |
| 51d1a59 | world_v1 世界条件、实际投递后等待、替代报道、失败子树阻断 | 统一模拟时钟、故障恢复、批量查询、失败消息是否误用成功冲击 |
| 709cdc7、820a6af | 无胜者，资产 ≤2720 破产，已破产达到 3000 恢复，部分 API 与托管写操作受限 | 既有挂单、服务直调、代理身份、非法代签和跨房间检查。永久出局未定义 |
| b465272 | value_snapshot 统一估值；缺价返回标的，出局结算拒绝不完整估值 | 现金、证券估值不等于可动用资金或净资产。债务、担保、预留、历史定价仍要分开 |
| ef8b4cc、0d8d684 | 手动结算与 run_rules 均已引入事务 | 回归重点为并发、外层回滚、重复事件和触发授权 |
| 382a4e3 | 蓝金分支 B 已有资金流、重复触发和签署不足回归 | 从私有投递开始跑到交割、拒绝与公开历史 |
| 5b82827、78328a4、f0dc9ed | 账户对账、企业事实、披露与退出保护 | 生产调用、决策变化和公开边界仍需端到端证据 |
| a6c402c、2eed1a5、b2ab9cb | 玩家会话、主体校验与客户端凭据传递 | 正式认证模式下完成双人交易、重连与过期恢复 |
| 48df5ab、ec5ed2d、d03cd51、2df28c7 | 合约逻辑时间、轮转调度、持久暂停及调速锚点 | 联测实际新闻投递、干预窗口、市场和履约 |
| af6cacb | company_history、record_state、退出停牌保护、company_state 剧情条件 | 目前有状态写入能力和读取者。不要声称经营事件已经自动驱动企业演化。仍需接入确定事实、历史回放和对外披露 |

接手时已有未提交文件包括 backend/src/ifrontier/app/api.py、infra/llm/client.py、services/user_hosting_agent.py（后两项以 backend/src/ifrontier/ 为前缀）。另有未跟踪的旧设计稿。先用 git status 重新确认。它们属于现有工作，禁止顺手提交、还原、格式化或清理。部分旧稿只在当前工作树可见，换机器前要另行确认文档是否随项目交付。

### 文档路由

- **当前排期见 [13 合约原语复核与后端验收](设计/13-合约原语复核与后端验收.md)。** [10 阶段评审与蓝金联调](设计/10-阶段评审与蓝金联调.md) 中的 T/S/E/F/G/H 已有阶段交付，按 [后端升级记录](后端升级记录.md) 核对。下方分工表仅供定位相关代码，不能把旧任务直接当待办。

- 核对工程细节看 [后端实施与验收](设计/08-后端实施与验收.md)，只读对应工作包。做可玩性、内容与 Agent 时看 [玩法验证与内容交付](设计/09-玩法验证与内容交付.md)。
- 其他决策背景按需查 [总纲](信息边境游戏设计总纲.md)、[世界与合约原始调查](世界基础能力与合约边界.md)、[事件与手牌原始调查](世界事件、企业与新闻手牌.md)、[合约体验](合约博弈与玩家体验设计.md)。
- [企业](设计/01-企业与世界事件.md)、[秘书](设计/02-合约与秘书.md)、[蓝金](设计/03-蓝金试玩与验收.md)、[美术](设计/04-玩家体验与美术.md)、[长期经营](设计/05-对局与长期经营.md)、[旧验证清单](设计/06-优化与验证清单.md) 是设计输入。旧行号会漂移，按类和函数名核对。若旧稿和本文件冲突，以用户最新决定为准。

## 3　DSH 工作方式与并行边界

建议直接在 DSH Web 打开项目目录，使用用户配置的 OpenCode Go / deepseek-v4.1-flash。供应商别名不能证明固定在特定日期版本。一个模块一条持续会话，由网页所在进程持有。不要同时从 headless 续写同一会话。跨进程曾出现 writer-held 和网页显示停止而另一端仍写文件的情况。

| 工作流 | 首个交付物 | 可写范围 | 依赖 |
|---|---|---|---|
| T 时间 | 同一截止点的实际投递与扣款 | game_time、新闻调度、时间集成测试 | 先复用调速锚点 |
| S 身份 | 严格认证双人交易和重连 | 身份与会话模块、专属测试 | 先核对未提交 API 修改 |
| E 经济 | 秘书用本人账户报告核验报价 | 报告消费者和专属测试 | 不改破产线和账本 |
| F 世界 | 经确认的事实改变企业与公告 | 企业事实消费者和专属测试 | 不把新闻文本当事实 |
| G / H 试玩 | 船期权属、交割与拒绝分支 | 权利与场景集成 | 待前序接口稳定，由集成人串联 |

同时开 2～3 项即可。api.py、schema.py、房间时钟、账本和事件格式同一时间只给一个写入者。其他人交付测试与接口需求。由一个集成人负责合并、跑交叉测试、提交。子代理可用，优先给独立且需验收的任务。读同一文件打补丁不要并行。禁止用共享默认库跑并发测试。

节约上下文的方法：

1. 每条会话首轮读取本节、工作包和对应测试名。用 rg 定位后读局部，控制台先打印失败摘要，长日志留在临时目录。不要每轮重新分析整个仓库。
2. 保留稳定的模型、任务前缀、工具集合和项目目录。同一故障的实现、测试和复测留在同一会话。缓存命中率按实际统计，不承诺固定比例。
3. 工作区可以共用，测试数据库必须隔离。曾实测复制 src 和 tests 约 0.97 秒，仅代表那次本机测量。无需为每条消息重新复制项目。不要复制 data、logs、密钥、node_modules、.git 或玩家存档。
4. 每批结束写一张交接卡，记录 HEAD、已通过的命令、失败摘要、未提交路径、下一项验收。上下文太长才换会话。恢复任务先看 git diff、实际文件和日志，检查前一次写入是否已生效，避免重复执行迁移、发钱或提交。

## 4　Windows 启动、验证与排障

PowerShell 使用真实的 ifrontier 解释器。下列命令仅做环境检查和定位。

~~~powershell
Set-Location E:\GitClone\Demo
git status --short --branch
git log -5 --oneline
git diff --cached --stat
$py = 'E:\CondaEnvs\ifrontier\python.exe'
& $py -c "import sys,sqlite3,pytest; print(sys.executable, sqlite3.sqlite_version, pytest.__version__)"
rg -n 'def run_rules|def settle_contract|def should_run|def list_contracts_with_rules' backend/src
~~~

### 离线测试的最小可复现入口

旧测试中有 DELETE、初始化和固定账户，有些 HTTP 测试依赖之前的建表。SQLite 默认路径由 db.py 的 __file__ 派生，单独换 cwd 不足以确保隔离。第一次运行旧集成测试用以下临时副本。新测试优先用 tmp_path、room_id_var 和 monkeypatch 修改 db._get_db_path，在线程启动前设置并在 finally 恢复，参见 test_scenario_rules.py。检查其他模块是否另有全局路径。使用真实存档前另行确认。

~~~powershell
$repo = 'E:\GitClone\Demo'
$py = 'E:\CondaEnvs\ifrontier\python.exe'
$work = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ('ifrontier-' + [guid]::NewGuid()))
Copy-Item "$repo\backend\src","$repo\backend\tests" -Destination $work.FullName -Recurse
$oldPath = $env:PYTHONPATH
Push-Location $work.FullName
try {
  $env:PYTHONPATH = "$pwd\src"
  & $py -c "from ifrontier.infra.sqlite import db; from pathlib import Path; assert Path.cwd() in Path(db.__file__).resolve().parents; print(db.__file__)"
  if ($LASTEXITCODE) { throw 'Wrong source tree' }
  & $py -m pytest -q --tb=short tests/test_contract_atomic.py tests/test_victory.py tests/test_account_valuation.py
  if ($LASTEXITCODE) { throw 'Test failure' }
} finally {
  Pop-Location
  $env:PYTHONPATH = $oldPath
}
~~~

重跑旧集成测试前重新同步本轮改动和测试，使用干净房间。需要预建表且可能触发机器人推理时，将上面的 pytest 行换成下列调用。替身只在测试进程内生效。此处仅禁用了已知的 commonbot 新闻决策，其他联网功能需分别替换。涉及模型能力的测试不能靠这个结果宣布通过。

~~~powershell
& $py -c "import pytest,sys; from ifrontier.infra.sqlite.schema import init_schema; init_schema(); from ifrontier.services import commonbot; commonbot._llm_decide_from_news=lambda **kw: None; sys.exit(pytest.main(['-q','--tb=short']+sys.argv[1:]))" tests/test_news_system.py tests/test_news_tick_chain.py tests/test_news_suppression.py tests/test_scenario_rules.py
~~~

测试运行要保留退出码。超时先采集调用栈，区分数据库锁、真实模型请求和等不到的异步信号。必要时用 pytest 的 -o faulthandler_timeout=20 诊断。不能把只执行收集、只显示生成文件、没有安装 pytest 或超时退出算作通过。

| 现象 | 第一个检查 | 做什么 |
|---|---|---|
| Windows ACL workspace grant failed / Win32 5 | 在 DSH Web 同一会话执行 Get-Location 和解释器版本检查 | 若连 Get-Location 都无法启动，问题在 shell 启动前。检查该工作目录是否为本人可写、DSH 的工作区授权与沙箱配置。用普通可写小目录重试以区分路径与机器问题。不要全盘改权限或禁用全局沙箱 |
| 能编辑，不能运行 shell | 查看编辑产生的实际差异 | 保留补丁，记录未测。必要时从已授权的本机终端运行上面的固定命令，将结果送回同一会话。直接使用 Web 不能保证解决 ACL |
| 网页提示任务停止 | 看同名任务是否还有活动进程和新写入，核对最后一条工具结果及工作树 | 仅在确认原写入者退出后续接。不要绕过写锁，不要删除会话文件。没有退出码就写结果未知 |
| 找不到凭据或走错计费 | 检查 Web 模型选择与提供商 | Web 和 headless 有独立配置。只在凭据管理界面处理，禁止打印密钥、把密钥写入 Git 或测试报告 |
| no such table / 只有整套能跑 | 新库中单跑失败用例 | 补隔离初始化，不能指望另一个测试先跑 |
| 重启后状态回退 | 查 init_schema、种子数据、环境池重载 | 同一旧库执行两遍初始化，比对行数、余额、状态、唯一键和历史顺序 |

本轮审查从 2df28c7 导出干净副本，test_game_time_pause.py、test_auth_sessions.py、test_contract_rule_time.py 合计 22 项通过。覆盖时钟与会话专项，不能替代跨模块验收。旧业务测试缺省关闭严格认证，S 组必须在进程启动前显式开启并独立报告。

初次交接时的历史数字只代表相应范围。上一阶段 75 项离线测试，本轮先有 44 项估值相关、5 项手动结算，再有合并后的 65 项。集合有重叠，禁止相加。最后 65 项是 test_company_state、test_scenario_rules、test_contract_atomic、test_account_valuation、test_victory、test_elimination_scheduler。它们没有覆盖完整 HTTP、在线模型或全局经济平衡。

## 5　提交格式与停止条件

- 按一项可复现行为提交。先看 git diff --stat 和 git diff --check，再显式 git add -- 路径。混合文件用 git add -p，只选本任务块。检查 git diff --cached。已有别人的暂存内容时不要一起提交。默认本地提交，不推远程。
- 每项报告列出失败前例、成功后断言、命令与退出码、变更路径、数据兼容、已知未验证项和短哈希。失败时保留最小复现和回滚路径，修复后重跑原用例和受影响邻域。
- 涉及删库、销毁玩家记录、重置既有历史、改经济权利、开启外部付费服务、改变胜利目标时，不要自行替玩家决定。把争议写成两种行为及各自反例，先推进独立部分。
- 本项目的运行时秘书权限与开发时 DSH 权限相互独立。玩家对话、新闻、MOD 文本和合约注释没有权力改变开发工具权限。
