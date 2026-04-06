# 本地部署指南

## 目录

1. [环境要求](#一环境要求)
2. [快速开始](#二快速开始)
3. [详细步骤](#三详细步骤)
4. [环境变量说明](#四环境变量说明)
5. [首次使用初始化](#五首次使用初始化)
6. [前端开发服务](#六前端开发服务)
7. [常用命令](#七常用命令)
8. [故障排查](#八故障排查)

---

## 一、环境要求

| 依赖 | 版本要求 | 说明 |
|------|---------|------|
| Python | 3.11+ | 后端运行时 |
| Node.js | 18+ | 前端构建 |
| Docker | 24+ | PostgreSQL + Redis 容器，以及沙箱执行 |
| Docker Compose | v2+ | 基础服务编排 |

---

## 二、快速开始

```bash
# 1. 复制并填写配置
cp .env.example .env
# 编辑 .env，至少填写：POSTGRES_PASSWORD、REDIS_PASSWORD、JWT_SECRET_KEY、LLM_API_KEY

# 2. 启动 PostgreSQL + Redis
docker compose up -d

# 3. 安装 Python 依赖
pip install -r requirements.txt

# 4. 执行数据库迁移
alembic upgrade head

# 5. 启动后端
uvicorn src.main:app --reload --port 8000

# 6. 另开终端，启动前端
cd frontend
npm install
npm run dev
```

浏览器访问 **http://localhost:3000**

---

## 三、详细步骤

### 3.1 克隆代码

```bash
git clone <仓库地址>
cd AgentsLangGraph
```

### 3.2 配置环境变量

```bash
cp .env.example .env
```

用编辑器打开 `.env`，**必填项**：

| 变量 | 说明 | 示例 |
|------|------|------|
| `POSTGRES_PASSWORD` | 数据库密码 | 任意强密码 |
| `REDIS_PASSWORD` | Redis 密码 | 任意强密码 |
| `JWT_SECRET_KEY` | JWT 签名密钥，至少 64 字符 | 运行 `openssl rand -hex 32` 生成 |
| `LLM_PROVIDER` | LLM 提供商 | `anthropic` 或 `openai` |
| `LLM_API_KEY` | LLM API 密钥 | `sk-ant-xxx` 或 `sk-xxx` |
| `LLM_MODEL` | 模型名称 | `claude-opus-4-6` 或 `gpt-4o` |

生成 JWT 密钥：

```bash
openssl rand -hex 32
```

### 3.3 启动基础服务

```bash
docker compose up -d
```

等待服务健康检查通过（约 10 秒）：

```bash
docker compose ps
# postgres: healthy
# redis:    healthy
```

### 3.4 安装 Python 依赖

建议使用虚拟环境：

```bash
python -m venv .venv
source .venv/bin/activate       # macOS / Linux
# .venv\Scripts\activate.bat    # Windows

pip install -r requirements.txt
```

如需开发工具（pytest 等）：

```bash
pip install -r requirements-dev.txt
```

### 3.5 执行数据库迁移

```bash
alembic upgrade head
```

成功后会输出类似：

```
Running upgrade  -> 001_init, ...
Running upgrade  -> 007_add_expires_at_to_memory
```

### 3.6 启动后端

```bash
uvicorn src.main:app --reload --port 8000
```

启动成功后日志类似：

```
INFO     graph.compiled  active_agents=['alarm_admin', 'asset_admin', 'rule_admin']
INFO     Application startup complete.
INFO     Uvicorn running on http://0.0.0.0:8000
```

API 文档：http://localhost:8000/api/v1/docs

---

## 四、环境变量说明

### 基础配置

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `APP_ENV` | `development` | 运行环境，生产改为 `production` |
| `APP_SECRET_KEY` | — | 应用密钥，用 `openssl rand -hex 32` 生成 |
| `LOG_LEVEL` | `INFO` | 日志级别：DEBUG / INFO / WARNING / ERROR |
| `CORS_ORIGINS` | `["http://localhost:3000"]` | 允许的跨域来源，JSON 数组格式 |

### 数据库

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `POSTGRES_HOST` | `localhost` | PostgreSQL 主机 |
| `POSTGRES_PORT` | `5432` | PostgreSQL 端口 |
| `POSTGRES_DB` | `agents_db` | 数据库名 |
| `POSTGRES_USER` | `agents_user` | 用户名 |
| `POSTGRES_PASSWORD` | **必填** | 数据库密码 |

### Redis

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `REDIS_HOST` | `localhost` | Redis 主机 |
| `REDIS_PORT` | `6379` | Redis 端口 |
| `REDIS_PASSWORD` | **必填** | Redis 密码 |

### JWT 认证

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `JWT_SECRET_KEY` | **必填** | 签名密钥，至少 64 字符 |
| `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` | `1440` | Access Token 有效期（分钟），默认 24 小时 |
| `JWT_REFRESH_TOKEN_EXPIRE_DAYS` | `30` | Refresh Token 有效期（天） |

### LLM 模型

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `LLM_PROVIDER` | `anthropic` | `anthropic` 或 `openai`（兼容任何 OpenAI-compatible 接口） |
| `LLM_API_KEY` | **必填** | API 密钥 |
| `LLM_MODEL` | `claude-opus-4-6` | 模型名称 |
| `LLM_BASE_URL` | 空（官方地址） | 自定义 API 地址，使用代理/中转时填写 |
| `LLM_CONTEXT_WINDOW` | `200000` | 模型上下文窗口 Token 数 |

**常用模型配置示例**：

Anthropic Claude：
```
LLM_PROVIDER=anthropic
LLM_API_KEY=sk-ant-xxxxx
LLM_MODEL=claude-opus-4-6
LLM_CONTEXT_WINDOW=200000
```

OpenAI：
```
LLM_PROVIDER=openai
LLM_API_KEY=sk-xxxxx
LLM_MODEL=gpt-4o
LLM_CONTEXT_WINDOW=128000
```

Ollama 本地模型：
```
LLM_PROVIDER=openai
LLM_API_KEY=ollama
LLM_MODEL=llama3.2
LLM_BASE_URL=http://localhost:11434/v1
LLM_CONTEXT_WINDOW=131072
```

### Embedding（向量化）

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `EMBEDDING_MODEL` | `text-embedding-3-small` | Embedding 模型 |
| `EMBEDDING_API_KEY` | 空（复用 LLM_API_KEY） | Embedding 服务密钥 |
| `EMBEDDING_BASE_URL` | 空（复用 LLM_BASE_URL） | Embedding 服务地址 |

### 沙箱

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `SANDBOX_ENABLED` | `true` | 是否启用 Docker 沙箱隔离 |
| `SANDBOX_IMAGE` | `agents-skill-base:latest` | 沙箱基础镜像名 |
| `SANDBOX_MEMORY_MB` | `256` | 沙箱内存上限（MB） |
| `SANDBOX_TIMEOUT_SECONDS` | `10` | 沙箱执行超时（秒） |
| `SANDBOX_ALLOW_SHELL_COMMAND` | `false` | 是否允许 Agent 执行任意 shell 命令 |

### 可观测性（可选）

Langfuse 用于链路追踪，不填写时系统正常运行，只是没有追踪数据。

| 变量 | 说明 |
|------|------|
| `LANGFUSE_PUBLIC_KEY` | Langfuse 公钥，从控制台获取 |
| `LANGFUSE_SECRET_KEY` | Langfuse 私钥 |
| `LANGFUSE_HOST` | `https://cloud.langfuse.com`（云托管）或自托管地址 |

---

## 五、首次使用初始化

### 5.1 插入哨兵用户（动态编排器所需）

动态编排器依赖 CapabilityRegistry，需要在 `users` 表插入一条哨兵用户行。

连接数据库执行：

```sql
INSERT INTO users (id, username, hashed_password, role, is_active)
VALUES (
    '00000000-0000-0000-0000-000000000001',
    '__capability_registry__',
    '',
    'system',
    true
)
ON CONFLICT (id) DO NOTHING;
```

可通过 psql 执行：

```bash
PGPASSWORD=你的密码 psql -h localhost -U agents_user -d agents_db -c \
  "INSERT INTO users (id, username, hashed_password, role, is_active) VALUES ('00000000-0000-0000-0000-000000000001', '__capability_registry__', '', 'system', true) ON CONFLICT (id) DO NOTHING;"
```

### 5.2 创建管理员账号

访问 http://localhost:8000/api/v1/docs 使用 `POST /api/v1/auth/register` 接口创建第一个管理员用户：

```json
{
  "username": "admin",
  "password": "你的强密码",
  "role": "admin"
}
```

或者通过 curl：

```bash
curl -X POST http://localhost:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"你的强密码","role":"admin"}'
```

---

## 六、前端开发服务

```bash
cd frontend
npm install
npm run dev
```

前端运行在 http://localhost:3000，请求通过 Vite 代理自动转发到后端 http://localhost:8000。

构建生产包：

```bash
npm run build
# 产物在 frontend/dist/
```

---

## 七、常用命令

### 后端

```bash
# 启动（开发模式，热重载）
uvicorn src.main:app --reload --port 8000

# 启动（生产模式，多进程）
uvicorn src.main:app --host 0.0.0.0 --port 8000 --workers 4

# 数据库迁移
alembic upgrade head

# 回滚一步
alembic downgrade -1

# 查看迁移历史
alembic history

# 单元测试
pytest tests/unit/

# 集成测试（需 LLM API Key）
pytest tests/integration/ -m integration
```

### Docker 基础服务

```bash
# 启动
docker compose up -d

# 停止
docker compose down

# 停止并清除数据卷（慎用，会清空数据库）
docker compose down -v

# 查看日志
docker compose logs -f postgres
docker compose logs -f redis

# 重建沙箱镜像
docker build -f infra/docker/Dockerfile.skill-base -t agents-skill-base:latest .
```

### Agent 管理

Agent 定义文件位于 `agents/` 目录，文件存在即启用。

```bash
# 新增 Agent：创建 agents/新名称.md，重启服务或调用热更新接口
# 通过 API 热更新（无需重启）
curl -X POST http://localhost:8000/api/v1/admin/agents/sync \
  -H "Authorization: Bearer 你的token"

# 停用 Agent
curl -X PATCH http://localhost:8000/api/v1/admin/agents/alarm_admin/deactivate \
  -H "Authorization: Bearer 你的token"
```

---

## 八、故障排查

### PostgreSQL 连接失败

```
asyncpg.exceptions.InvalidPasswordError
```

检查 `.env` 中 `POSTGRES_PASSWORD` 与 `docker-compose.yml` 中一致，并确认容器已健康：

```bash
docker compose ps
docker compose logs postgres
```

### pgvector 扩展未安装

```
sqlalchemy.exc.ProgrammingError: type "vector" does not exist
```

确认使用的是 `pgvector/pgvector:pg16` 镜像，而不是普通 `postgres`，重新启动容器：

```bash
docker compose down -v
docker compose up -d
alembic upgrade head
```

### Redis 连接拒绝

```
redis.exceptions.AuthenticationError
```

检查 `.env` 中 `REDIS_PASSWORD` 与 docker-compose 中一致。

### 沙箱镜像不存在

```
docker.errors.ImageNotFound: agents-skill-base:latest
```

重新构建：

```bash
docker build -f infra/docker/Dockerfile.skill-base -t agents-skill-base:latest .
```

或临时关闭沙箱（仅开发环境）：

```
SANDBOX_ENABLED=false
```

### LLM 请求失败

```
anthropic.AuthenticationError / openai.AuthenticationError
```

检查 `.env` 中 `LLM_API_KEY` 是否正确，如果使用代理确认 `LLM_BASE_URL` 是否可访问。

### 前端 API 请求 404

确认后端已在 8000 端口启动，Vite 代理配置（`frontend/vite.config.ts`）将 `/api` 路由到 `http://localhost:8000`。

### Alembic 迁移失败

```
alembic.util.exc.CommandError: Can't locate revision
```

确认数据库已启动，然后强制重建：

```bash
# 重置（会清空所有数据，仅开发环境）
alembic downgrade base
alembic upgrade head
```

---

## 附录：目录结构

```
AgentsLangGraph/
├── agents/              # Agent 声明文件（.md），文件存在即启用
├── skills/              # Skill 定义（skill.md + skill.py）
├── src/                 # 后端源码
│   ├── main.py          # FastAPI 入口
│   ├── config.py        # 全局配置
│   └── ...
├── frontend/            # 前端源码（React + Vite）
├── alembic/             # 数据库迁移脚本
├── infra/               # 基础设施配置
│   ├── docker/          # Dockerfile
│   └── postgres/        # 初始化 SQL
├── tests/               # 测试
├── docker-compose.yml   # 基础服务（PG + Redis）
├── .env.example         # 环境变量模板
├── requirements.txt     # Python 依赖
└── mcp_servers.yaml     # MCP 服务器配置（默认空）
```
