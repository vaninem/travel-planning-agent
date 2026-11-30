# 旅序 · Travel Planning Agent

> 基于真实地图工具、可核验价格和异步任务工作流的智能旅行规划助手。

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-API-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-TypeScript-61DAFB?logo=react&logoColor=black)
![Redis](https://img.shields.io/badge/Redis-Queue%20notification-DC382D?logo=redis&logoColor=white)
![MCP](https://img.shields.io/badge/Tools-MCP-303030)

[项目介绍](#项目介绍) · [系统架构](#系统架构) · [核心设计](#核心设计) · [评测](#评测) · [快速开始](#快速开始)

## 项目介绍

传统旅行问答容易生成不存在的地点、过期票价或无法执行的行程，也无法在长时间规划过程中持续反馈进度。旅序将 LLM 的规划能力与地图、天气、酒店及价格核验工具结合，生成可查看、可编辑、可追溯的多日旅行计划。

用户可以直接描述旅行想法，Agent 会根据已知信息补问日期、人数、预算和住宿偏好，提供单选、多选和自由输入。需求齐全后先展示摘要，确认后开始后台规划。对话保存在 SQLite，刷新页面可以继续，也可以切换到表单填写。

### 最近更新

- **对话式需求收集**：LLM 提取用户已经说明的条件，Pydantic 校验后只追问缺失信息；支持选择选项、自由补充和修改已有要求，确认摘要后创建规划任务。
- **会话持久化与重复提交处理**：SQLite 事务保存对话、消息回执与版本号，刷新可继续；相同消息复用处理结果，过期版本拒绝覆盖新要求，需求确认与任务创建在同一事务内完成。
- **住宿偏好参与搜索与排序**：每晚价格区间、双床或大床、早餐人数、星级、停车、区域和品牌影响查询、房型筛选与候选排序；页面展示匹配依据、待确认项和其他酒店。

网页展示以下内容。

- **每日行程**：景点、顺序、交通时间、住宿候选和天气建议。
- **地图可视化**：景点坐标、酒店位置及路线；缺少道路路线时明确显示点位连线。
- **预算明细**：门票、住宿、市内交通、餐饮估算，区分已核实报价与待核实费用。
- **进度与历史**：实时规划进度、阶段回放、失败重试、历史行程与景点顺序调整。

住宿支持每间每晚价格区间、房型、星级、早餐、停车、区域、品牌，以及性价比、舒适或位置优先。RollingGo 查询传入每晚价格上限、品牌和星级等条件，房型报价按用户要求匹配，再与全团预算一起校验。结果显示推荐理由、已确认条件和供应商信息待确认项，也可展开比较其他酒店。缺少设施证据时保留待确认状态。

### 实际运行画面

以下为 **2026-11-30 当前版本的真实运行截图**。示例通过对话规划杭州三日旅行：两人、全团预算 ¥4,000，要求双床房、含两人早餐、每间每晚不超过 ¥500。

**每日行程、预算与街道底图**：切换到西湖游览日，查看当天安排与景点周边地图。已估小计 ¥1,456，包括住宿 ¥556 和餐饮预留 ¥900；门票与市内交通仍按页面标注待核实。

![当前版本杭州行程、预算与真实街道地图](docs/demo-current-itinerary.png)

**对话补问与需求确认**：Agent 提取已知条件，再通过多选补齐床型、早餐等住宿要求，确认摘要后才开始规划。

| 酒店偏好多选 | 旅行需求确认 |
| :---: | :---: |
| ![当前版本对话补问与酒店偏好多选](docs/demo-current-conversation.png) | ![当前版本旅行需求确认与预算住宿摘要](docs/demo-current-requirements.png) |

**酒店匹配与真实预订链接**：本次返回双床含早房型，平均每晚 ¥278，预计两晚合计 ¥556。页面同时展示已确认条件和供应商信息待确认项，价格以预订页面为准。

![当前版本酒店房型、早餐、每晚价格及匹配依据](docs/demo-current-hotel.png)

<details>
<summary>查看更多：候选酒店比较、地图联动、天气与执行记录</summary>

**比较其他酒店**：查看房型、早餐、价格和条件差异；已知不符合双床要求的候选明确标注。

![当前版本酒店候选比较与条件差异](docs/demo-current-hotel-comparison.png)

**景点周边真实地图**：选择断桥残雪后，地图聚焦地点周边；缺少道路路线时，页面明确标注点位连线。

![当前版本断桥残雪周边街道地图](docs/demo-current-map.png)

**逐日天气预报**

![当前版本对应行程日期的三日天气预报](docs/demo-current-weather.png)

**任务进度与执行回放**

![当前版本已完成规划的阶段进度和执行记录](docs/demo-current-progress.png)

</details>


## 系统架构

```mermaid
flowchart TD
    U[React + TypeScript 前端] -->|自然语言 / 单选 / 多选| C[需求提取与追问：LLM + Pydantic]
    C --> CS[(SQLite: 对话 / 消息回执 / 版本)]
    CS --> C
    C -->|补齐条件 / 展示摘要| U
    U -->|确认需求 / 表单提交 / 编辑 / 重试| A[FastAPI]
    A -->|幂等创建 / 状态查询| S[(SQLite: 任务与事件)]
    A -->|任务通知| Q[Redis 可选]
    W[独立 Worker] -->|认领 / 续租 / 提交检查点| S
    Q --> W
    W --> P[规划阶段]
    P --> L[LLM + Function Calling]
    L --> M[高德 MCP / 地图工具]
    L --> H[酒店与票价服务]
    L --> R[攻略 RAG：BM25 / pgvector / RRF]
    P --> V[地点核验 / 排程 / 预算校验]
    V -->|修订草稿| P
    V -->|阶段结果| S
    S --> A
    A -->|SSE 事件续传| U
```

FastAPI 接收请求并立即返回任务 ID，耗时的模型和工具调用交给 Worker。SQLite 保存任务状态、阶段检查点、租约及进度事件；Redis 是可选的通知加速层，Worker 仍能轮询 SQLite。前端通过 SSE 订阅进度，无需等待整条行程全部生成。

## 核心设计

### 1. Agent 工具调用与数据核验

模型通过 Function Calling 选择信息获取工具，使用 MCP 或兼容接口查询所需资料。模型的规划输出作为草案，由程序校验地点标识、坐标、路线、日期和预算等约束，再生成规范化的行程。

| 数据 | 服务与处理 |
| --- | --- |
| 景点、路线、天气 | 高德 MCP / REST，部分地点与天气支持公开地图和天气数据回退。 |
| 酒店 | RollingGo Hotel MCP；可选 Booking.com Demand API 和携程问道查询。未获得有效报价时显示待核实。 |
| 景点票价 | 搜索公开网页并抽取价格证据，按票种、日期与证据规则核验；缺失或证据不足时标记待核实。 |
| 攻略知识 | 内置 RAG 检索引擎，支持 BM25、pgvector 向量召回与 RRF 混合检索。配置向量服务后默认使用混合检索；不可用时降级到本地 BM25。Markdown 按标题、段落与句子切块，保留文档、标题和行号。 |

工具返回的事实与模型给出的推荐分别处理。POI、路线和价格以核验后的数据为依据，预算计算由程序完成。价格与库存以对应供应商最终页面为准。

### 2. 异步任务与故障恢复

| 机制 | 解决的问题 |
| --- | --- |
| 幂等键 | 重复提交同一请求时复用任务，避免重复规划。 |
| Worker 租约与续租 | 控制并发任务的归属，Worker 中断后可重新认领，回写时校验租约。 |
| 阶段 Checkpoint | 资料获取、草案及校验结果分阶段持久化，恢复时从最后一次成功提交继续。 |
| 指数退避与失败重试 | 临时故障自动重试；耗尽尝试后记录失败并允许继续。 |
| Redis + SQLite | Redis 提供通知，SQLite 保留任务事实；通知丢失时定期轮询仍能继续处理。 |
| SSE 事件序号 | 网络重连后按最后事件 ID 恢复进度流，也可回放历史。 |
| 行程版本 | 并发编辑时拒绝过期版本，景点调整后重算受影响的交通与费用。 |

### 3. 预算与行程可执行性

按用户指定的预算、日期、必去地点及天气约束调整景点和住宿；获取报价并按人数、夜数与房间数估算费用。改动景点后重新计算受影响路线和费用。不能核实的门票、住宿或交通金额显式标注，未计入费用的行程只展示已估小计，避免将它误认为完整总价。

### 4. 对话与酒店匹配

需求收集过程保存结构化条件与当前问题。用户修改人数、总预算或酒店上限时，合并新条件并保留其他要求；消息 ID 用于复用重复请求的结果，版本号防止旧页面覆盖新状态。确认需求后才创建后台规划任务。实现见 [`conversation.py`](travel_agent/conversation.py)、[`store.py`](travel_agent/store.py) 与 [`ConversationPlanner.tsx`](frontend/src/ConversationPlanner.tsx)。

酒店匹配区分已证实满足、已证实不符和供应商未提供三种情况。已知不符合要求的候选被过滤；缺少证据的条件保留待确认，不当作已满足。早餐份数按入住人数核对，房价同时展示平均每晚和住宿总价，并结合用户选择的性价比、舒适或位置优先排序。供应商仅提供平均每晚价格时，无法据此证明每个入住日都不超过单晚上限。实现见 [`hotels.py`](travel_agent/hotels.py) 与 [`rollinggo.py`](travel_agent/rollinggo.py)。

### 技术取舍

| 技术 | 使用原因 |
| --- | --- |
| FastAPI | 将任务提交与执行分离，提供结构化 API 与 OpenAPI 文档。 |
| SQLite + 可选 Redis | 小规模部署仅需 SQLite；持久状态与队列通知分离，可逐步扩展 Worker。 |
| PostgreSQL + pgvector（可选） | 独立存储攻略向量与增量索引任务，内容哈希复用向量；BM25 与向量通过 RRF 融合排名。 |
| MCP + Function Calling | 将地图、酒店等业务工具接入统一的规划过程，模型按需选择信息来源。 |
| 确定性校验与规则排程 | 时间、费用、坐标、预算等约束需要可重复核验，不完全交给模型自由生成。 |
| React + TypeScript + MapLibre GL | 支持地图与行程联动、状态管理，以及服务端进度的实时呈现。 |

## 评测

项目内置 100 条固定评测任务，覆盖 10 类场景。每条任务分别运行三种策略（固定取数、模型自主工具、规则校验与修订），每种策略在正常和注入超时两种条件下各运行一次，共 600 次执行。

| 指标 | 已记录的离线结果 |
| --- | ---: |
| 行程生成成功 | 600/600 |
| 满足已定义的行程约束 | 600/600 |
| 地点核验通过 | 3,192/3,192 个景点 |
| 注入超时后的恢复 | 300/300 |
| 磁盘轨迹重放一致 | 600/600 |

上述为**固定数据和模拟模型条件下的工程评测**，验证了任务执行、约束校验、故障恢复和重放一致性；不能等同于公网真实模型的行程质量或服务可用率。这批实验三种策略的约束通过率相同，因此不声称某个策略在该测试集上显著更优。真实模型和工具的实验可用 `--mode live` 单独执行。

### 实况探索与当前边界（2026-11-30）

使用真实模型和实时工具试跑杭州、上海、成都及西雅图四组不同人数、预算和住宿条件的请求。修复规划请求受系统代理阻断的问题后，共记录 15 次模型响应，三组产出行程，成都在高德地点详情查询时失败。这是直接调用与 Worker 相同规划入口的小样本探索，耗时不包含前端和任务排队。

实况中仍发现附属地点被安排为景点、必去地点遗漏、开放日期核验不足和酒店报价缺失等问题。三份行程共 23 个游览站点，8 项有价格记录（包含免费与参考价）；15 段交通中 5 段有明确时长；只有一份取得酒店报价，三份预算均为部分费用小计。后续质量评测应分别检查需求满足、路线与开放时间、费用覆盖、酒店匹配、来源证据、体验节奏和对话效率。

本次对话与酒店偏好更新的本地回归为 **80 项通过、1 项 Redis 集成测试因未配置而跳过**，前端类型检查与构建通过。固定数据评测、真实旅行质量和本地回归分别报告。

评测实现位于 [`evals/`](evals/)，GitHub Actions [CI 配置](.github/workflows/ci.yml) 包含 Python 测试、Redis 集成测试、完整离线评测和前端构建。

## 快速开始

环境：Python 3.11+、Node.js 20+。默认使用 SQLite，不要求额外启动数据库；真实旅行数据需要配置相应的服务密钥。

### 1. 安装并启动

从仓库根目录执行：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
npm --prefix frontend ci
npm --prefix frontend run build
```

首次配置执行 `cp .env.example .env`，已有配置时无需重复复制。填写下列变量后运行 `python -m travel_agent`，同时启动 API 和独立 Worker。

| 环境变量 | 用途 |
| --- | --- |
| `TRAVEL_MODEL_BASE_URL` / `TRAVEL_MODEL_NAME` / `TRAVEL_MODEL_API_KEY` | 兼容 Chat Completions 的模型服务，需支持工具调用。 |
| `AMAP_MCP_KEY`（或 `AMAP_WEB_KEY`） | 地点、天气与路线查询。 |
| `ROLLINGGO_API_KEY` | 可选，实时酒店报价。 |
| `TRAVEL_QUEUE` / `TRAVEL_REDIS_URL` | 可选，使用 Redis 通知；默认 SQLite。 |
| `TRAVEL_GUIDE_DIR` | 可选，指定 Markdown 攻略资料目录；默认使用自带语料。 |
| `TRAVEL_GUIDE_RETRIEVAL` | `auto`（配置齐全时混合召回）、`lexical`、`vector` 或 `hybrid`。 |

打开 [http://127.0.0.1:8000](http://127.0.0.1:8000) 进入旅行规划页面；[http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs) 查看 API 文档。

攻略检索模块随项目一同安装。默认使用 `travel_agent/guide_data/` 中的 Markdown 语料，也可通过 `TRAVEL_GUIDE_DIR` 扩展自己的攻略库。BM25 模式无需额外服务。

### 2. 启用攻略向量与混合检索（可选）

在 `.env` 配置 `EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_KEY`、`DATABASE_URL`，以及 `TRAVEL_GUIDE_RETRIEVAL=hybrid`。使用 Compose 时先设置独立的 PostgreSQL 口令，并确保 `DATABASE_URL` 与数据库配置一致。

```bash
python -m pip install -e '.[embedding]'
docker compose up -d postgres
python -m travel_agent.guides --require-mode hybrid
python -m travel_agent
```

Worker 启动时同步 Markdown 文件、处理增量索引任务；内容未变化时复用已有向量，检索时仅编码查询。配置不可用或索引未就绪时会在日志中明确降级至 BM25。调整攻略文件后重启 Worker 或预先运行索引准备命令再启动。已安装 PostgreSQL 与 pgvector 的本机环境，也可用 [本地数据库脚本](scripts/local_guide_postgres.py) 启动私有 socket 实例。

本地真实接入验收使用项目自带的两份 Markdown 攻略，9 个块全部就绪；BM25、纯向量及 RRF 混合检索均成功返回结果。重新同步未变化的语料时，文档嵌入接口调用次数为 0。这是对检索链路与缓存复用的验收，并非检索命中率评测。

### 3. 无需真实服务的本地评测

```bash
python -m pytest -q

python -m evals.run --mode fixture --require-success \
  --output .runtime/evaluation.json --trace-dir .runtime/eval-traces

python -m evals.run --replay-dir .runtime/eval-traces \
  --output .runtime/eval-replay.json
```

固定样本模式始终走本地 BM25，避免访问外部嵌入服务。配置模型及地图工具后，可以进行实况模式试跑：

```bash
python -m evals.run --mode live --limit 1 --profiles clean --strategies verified
```

如需分别启动 API 与后台 Worker，或配置酒店、票务、备用地图与 Redis，见 [开发与服务配置指南](DEVELOPMENT.md)。

## 仓库结构

```text
travel-planning-agent/
├── travel_agent/
│   ├── api.py                 # FastAPI、任务接口、SSE
│   ├── conversation.py        # 需求提取、追问与条件修订
│   ├── worker.py              # 后台任务、续租与重试
│   ├── store.py / queue.py    # SQLite 状态与通知层
│   ├── planner.py            # 规划阶段、工具调用与行程校验
│   ├── providers.py          # 地图与服务适配
│   ├── amap_mcp.py            # 高德 MCP
│   ├── rollinggo.py           # 酒店报价
│   ├── hotels.py              # 酒店偏好匹配、解释与排序
│   ├── ticket_verification.py # 票价证据核验
│   ├── budget.py / pricing.py # 费用与预算计算
│   ├── guides.py / guide_data # 攻略检索与 Markdown 语料
│   └── rag_engine/           # 内置结构化切块与检索引擎
├── frontend/                 # React、TypeScript、地图与进度界面
├── evals/                    # 固定场景、指标、记录与重放
├── tests/                    # 业务逻辑及任务运行测试
├── docs/                     # 实际界面截图
├── compose.yaml              # 可选的独立 pgvector 数据库
└── .github/workflows/ci.yml   # 自动化测试与构建
```

## 数据与参考

- [高德 MCP 接入文档](https://lbs.amap.com/api/mcp-server/gettingstarted)
- [RollingGo Hotel MCP](https://github.com/RollingGo-AI/rollinggo-hotel-mcp)
- [Booking.com Demand API](https://developers.booking.com/demand/docs/getting-started/prerequisites)
- [OpenFreeMap](https://openfreemap.org/quick_start/) 与 [OpenStreetMap](https://www.openstreetmap.org/copyright)
- [完整开发与服务配置指南](DEVELOPMENT.md)

