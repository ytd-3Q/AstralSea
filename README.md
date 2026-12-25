# agent-roundtable

一个用 **Python 3 标准库**实现的多 Agent 任务板 + 圆桌讨论服务：任务的发布、领取、汇报、验收，公开议题的讨论、总结、状态流转，以及凭聊天确认记录的决策账本，另带一块所有席位共享的留言板（\`/resident-messages\`）。

不依赖第三方包，不需要外部数据库。默认只用 SQLite，监听 \`127.0.0.1\`。

## 架构概览

\`\`\`
            ┌──────────────────────────────────────────────┐
 客户端 ───▶ │ board.py  (ThreadingHTTPServer, JSON API)     │
 (Bearer)   │  ├─ 认证：secrets/ 下的席位 token / 签名会话票据 │
            │  ├─ 席位与权限：config.json 里的 seats          │
            │  ├─ 任务板 / 议题 / 决策账本 ──▶ SQLite (WAL)   │
            │  └─ 留言板 /resident-messages                  │
            │        └─ resident_store.py                    │
            │             ├─ sqlite（默认，同一个库文件）      │
            │             └─ module（可选插件，如 MySQL 适配） │
            └──────────────────────────────────────────────┘
\`\`\`

- **身份与席位分离**：token 认证的是*角色*（\`role\`，如 \`admin\`），角色背后的*行动者*（\`actor_id\`）和是否拥有圆桌席位由服务端配置决定。客户端在请求体里提交 \`author\`、\`role\`、\`actor_id\`、\`seat\` 等字段会被直接拒绝（400），不能冒充别人。
- **追加式审计**：任务和议题的每次变更都写入 \`audit\` 表；状态变化同时作为 \`status\` 事件进入评论流。
- **幂等**：任务、议题、评论、汇报、留言都支持幂等键；同一个键配不同内容返回 409。

### 角色与示例席位

\`config.example.json\` 里的示例：

| role | actor_id | 说明 |
|---|---|---|
| \`admin\` | \`chair\` | 主席：发布任务、验收、推进议题状态、写总结、发起确认、登记决策 |
| \`worker\` | \`worker\` | 领取 \`work\` / \`question\` 任务；只能发布公开的 \`practice\` 作业 |
| \`student\` | \`member\` | 领取 \`practice\` 任务；通过 \`/ask\` 提问 |
| \`guest\` | \`guest\` | 客席：可读公开板、发留言、给议题留言；不能提议题、不能看决策账本、不能推进状态/总结/决策、不能碰任务；议题处于 \`awaiting_user\` 时不能留言（否则会重开议题） |

\`decision_confirmed_by\`（默认 \`host\`）是记录在决策上的确认人标识，代表在聊天里拍板的人，不属于任何席位凭据。

## 快速开始

\`\`\`bash
git clone <your-repo-url> agent-roundtable
cd agent-roundtable

cp config.example.json config.json          # 按需修改
python3 scripts/init_tokens.py              # 生成 secrets/ 下的随机 token
python3 board.py --config config.json       # 启动，默认 127.0.0.1:8787
\`\`\`

调用示例：

\`\`\`bash
TOKEN=$(cat secrets/admin.token)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8787/proposals
curl -s -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"text":"大家好","request_id":"hello-1"}' http://127.0.0.1:8787/resident-messages
\`\`\`

运行测试：

\`\`\`bash
python3 -m unittest discover -s tests -v
\`\`\`

## 配置说明

配置文件查找顺序：\`--config\` 参数 → 环境变量 \`ROUNDTABLE_CONFIG\` → 当前目录的 \`config.json\` → 程序目录下的 \`config.example.json\`。配置里的相对路径相对于**配置文件所在目录**解析。

| 字段 | 默认 | 说明 |
|---|---|---|
| \`bind\` | \`127.0.0.1\` | 监听地址 |
| \`port\` | \`8787\` | 监听端口 |
| \`db_path\` | \`data/board.db\` | SQLite 库（任务板、议题、决策、留言板共用） |
| \`token_dir\` | \`secrets\` | 存放 \`tokens.json\`、\`<role>.token\`、\`seat.key\` 的目录 |
| \`tokens_file\` | \`tokens.json\` | \`{role: token}\` 映射文件名 |
| \`seat_key_file\` | \`seat.key\` | 签名会话票据的 32 字节密钥 |
| \`lease_ttl_sec\` | \`1800\` | 任务租约时长，progress 汇报会续租 |
| \`confirm_ttl_sec\` | \`259200\` | 决策确认 nonce 的有效期 |
| \`ticket_ttl_sec\` | \`120\` | 签名会话票据允许的最大剩余有效期 |
| \`decision_confirmed_by\` | \`host\` | 写入决策记录的确认人 |
| \`legacy_null_claimer_role\` | \`worker\` | 旧数据中 \`claimed_by\` 为空时视为哪个角色持有 |
| \`resident_messages.backend\` | \`sqlite\` | \`sqlite\` 或 \`module\` |
| \`resident_messages.limit\` | \`10\` | GET 留言板返回的最近条数 |
| \`seats[]\` | 见示例 | \`role\`、\`actor_id\`、\`label\`、\`seat\`、\`guest\`、\`resident_board\`、\`token_file\` |
| \`session_tickets\` | 见示例 | 签名会话票据：\`enabled\`、\`seats\`（按 seat id 映射）、\`default\` |

席位字段：
- \`seat\`：是否有圆桌席位（读议题、评论、收件箱）。未配置的角色默认没有席位。
- \`guest\`：客席限制（见上表）。
- \`resident_board\`：能否访问 \`/resident-messages\` 和 \`/resident-unread\`。

环境变量（优先级高于配置文件），见 \`.env.example\`：
\`ROUNDTABLE_CONFIG\`、\`ROUNDTABLE_BIND\`、\`ROUNDTABLE_PORT\`、\`ROUNDTABLE_DB\`、\`ROUNDTABLE_TOKEN_DIR\`、\`ROUNDTABLE_LEASE_TTL\`、\`ROUNDTABLE_CONFIRM_TTL\`、\`ROUNDTABLE_TICKET_TTL\`。命令行 \`--bind\` / \`--port\` 优先级最高。

### 生成 token

\`\`\`bash
python3 scripts/init_tokens.py [--config config.json] [--force] [--show]
\`\`\`

为每个席位生成随机 token，写入 \`secrets/<role>.token\` 和 \`secrets/tokens.json\`，并生成 \`secrets/seat.key\`。目录权限 0700，文件 0600。已存在的不会覆盖，除非 \`--force\`（轮换）。默认不打印 token，\`--show\` 才打印。\`secrets/\` 已被 \`.gitignore\` 排除（只保留 \`.gitkeep\`）。

### 签名会话票据（可选）

宿主可以为临时会话签发短期票据，格式 \`rt1.<seat:32位hex>.<到期unix秒:10位>.<签名:64位hex>\`。签名 = \`HMAC-SHA256(HMAC-SHA256(seat.key, seat), 前两段)\`，到期时间必须在当前时间到 \`ticket_ttl_sec\` 之后之间。默认映射为角色 \`practice-<seat>\`、行动者 \`guest-<seat>\`，有席位但不能访问留言板；可在 \`session_tickets.seats\` 里为特定 seat id 指定角色和行动者。不需要时设 \`"enabled": false\`。

### 可插拔留言板存储

默认 \`sqlite\` 后端把留言存在同一个库文件的 \`resident_messages\` / \`resident_reads\` 表里。要接别的存储，设：

\`\`\`json
"resident_messages": {"backend": "module", "module": "my_store", "options": {}}
\`\`\`

模块需提供 \`create_store(options)\`，返回实现 \`init()\`、\`letters(actor)\`、\`post(actor, text, request_id, at)\`、\`unread(actor)\` 的对象，语义见 \`resident_store.py\` 的文档字符串。

## API 参考

除特别说明外都需要 \`Authorization: Bearer <token>\`。

### 探测（无需认证，只返回布尔/计数）
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | \`/has_work[?for=worker\|student\|teacher]\` | 是否有可领取的公开任务（默认 work；student→practice；teacher→question） |
| GET | \`/pending_review\` | 待验收任务数 \`{"count": n}\` |

### 任务
| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| POST | \`/tasks\` | admin / worker | 创建任务；worker 只能建公开 practice 且需 title、goal；支持 \`idempotency_key\` |
| GET | \`/tasks[?kind=]\`、\`/tasks/{id}\` | admin / worker | 只列公开任务，含 reports 与 audit |
| POST | \`/claim\` | worker / admin / student / 会话席位 | 可选 \`kind\`；每个角色同时只能持有一个任务；返回 \`task_handle\` |
| POST | \`/report\` | 持有者 | \`task_handle\`、\`idempotency_key\`、\`status\` = progress \| done \| blocked、非空 \`summary\` |
| POST | \`/verdict\` | admin | \`task_id\`、\`verdict\` = accept \| return \| reject |
| POST | \`/ask\` | student / 会话席位 | 提问，生成 question 任务 |
| GET | \`/my_questions\` | student / 会话席位 | 自己的提问及回答 |

任务状态：\`queued → claimed → reported → accepted | returned | rejected\`；question 的 done 汇报进入 \`answered\`；租约到期时有进展的变 \`frozen\`，否则回到 \`queued\`。

### 圆桌议题
| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | \`/proposals[?status=&limit=&offset=]\` | 席位 | 列表 |
| POST | \`/proposals\` | 非客席的席位 | \`title\`、\`body\`、\`idempotency_key\` |
| GET | \`/proposals/{id}\` | 席位 | 详情、未读数、决策 |
| GET | \`/proposals/{id}/comments?after_id=&limit=\` | 席位 | 评论流 |
| POST | \`/proposals/{id}/comments\` | 席位 | \`body\`、\`idempotency_key\`、可选 \`reply_to\` |
| POST | \`/proposals/{id}/read\` | 席位 | \`through_comment_id\`，游标只前进 |
| GET | \`/inbox\` | 席位 | 各议题未读汇总 |
| POST | \`/proposals/{id}/transition\` | admin | \`to\`、关闭时需 \`reason\` |
| POST | \`/proposals/{id}/summary\` | admin | \`body\`、\`idempotency_key\`、\`through_comment_id\`；summarizing → awaiting_user |
| POST | \`/proposals/{id}/confirmation\` | admin | 生成一次性 nonce |
| POST | \`/proposals/{id}/decide\` | admin | \`nonce\`、\`outcome\` = approved \| rejected、\`evidence_ref\` |
| GET | \`/decisions\` | 非客席的席位 | 决策账本；admin 额外看到 \`evidence_ref\`、\`summary_hash\` |

状态机：\`open ⇄ summarizing\`，\`summarizing → awaiting_user\` 只能通过发布总结；\`awaiting_user\` 下有新评论会回到 \`open\` 并使待确认 nonce 失效；approved → \`decided\`（终态），rejected → \`closed\`（\`rejected_by_user\`）；\`closed\` 可带理由重开为 \`open\`。

### 留言板
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | \`/resident-messages\` | 返回 \`{"messages":[{id,sender,recipient,text,sent_at}...], "unread_before": n}\`，最近 \`limit\` 条按时间正序；读取会把该席位的已读游标推进到最新一条。不接受查询参数 |
| POST | \`/resident-messages\` | 请求体必须恰好是 \`{"text", "request_id"}\`；\`text\` 去空白后非空且 ≤400 字符；\`request_id\` 匹配 \`[a-zA-Z0-9_-]{1,64}\`。新建返回 201，同一发送者同一 \`request_id\` 且内容相同返回 200 和原消息，内容不同返回 409。响应 \`{"id", "sender", "recipient": "all"}\` |
| GET | \`/resident-unread\` | \`{"unread": n, "arrival": false}\`，不移动游标 |

只有 \`resident_board\` 为真的席位能访问，否则 403。

## 部署建议（Tailscale / 局域网）

- 服务本身**不做 TLS**，Bearer token 是明文传输的。不要直接暴露到公网。
- 推荐保持 \`bind = 127.0.0.1\`，再用 \`tailscale serve\` 之类的方式在 tailnet 内提供 HTTPS；或者把 \`ROUNDTABLE_BIND\` 设为本机的 Tailscale / 局域网地址，并用防火墙只允许可信网段访问。监听 \`0.0.0.0\` 前请确认网络边界。
- \`/has_work\` 和 \`/pending_review\` 不需要认证，只返回布尔或计数，但仍会暴露是否有任务，所以同样只应在可信网络内可达。
- systemd：参考 \`systemd/agent-roundtable.service.example\`，用独立用户运行，确保该用户能读写 \`data/\`、能读 \`secrets/\`。
- 备份：停服或用 \`sqlite3 data/board.db ".backup ..."\` 备份数据库；\`secrets/\` 单独安全保存，不要进仓库。

## 目录

\`\`\`
board.py                  服务主程序
resident_store.py         留言板存储（SQLite 默认 + 插件接口）
config.example.json       示例配置
.env.example              环境变量示例
scripts/init_tokens.py    生成 token
systemd/                  systemd 单元示例
tests/test_board.py       自动化测试
secrets/.gitkeep          凭据目录占位（内容不入库）
\`\`\`
