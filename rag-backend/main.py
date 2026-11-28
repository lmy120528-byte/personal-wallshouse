"""
main.py — 数字分身聊天服务

作用：启动一个 API 服务，接收用户的聊天请求，
     从知识库检索相关内容 → 组装提示词 → 调用 DeepSeek → 返回回答。

用法：python3 main.py
     服务启动在 http://localhost:8000
     聊天接口：POST /chat（一次性返回）
     流式接口：POST /chat/stream（逐字输出）
"""

import os
import json
import ssl
import http.client
import urllib.request
import urllib.error
from datetime import datetime, timedelta
from urllib.parse import urlparse

# 强制离线加载 Embedding 模型（2026-10-18）：
# 模型懒加载时会先联网检查 hf-mirror.com，服务器出网不稳时提问会卡死几分钟。
# 模型已缓存在本地，离线模式直接读缓存，摆脱网络依赖。
os.environ.setdefault("HF_HUB_OFFLINE", "1")

from retriever import Retriever
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, JSONResponse
from pydantic import BaseModel

# ============================================================
# 配置
# ============================================================
DEEPSEEK_API = "https://api.deepseek.com/v1/chat/completions"
MAX_RETRIEVED = 8      # 每次最多检索几条知识
MAX_HISTORY = 6         # 对话历史最多保留几轮（单数会取整）
LOG_FILE = os.path.join(os.path.dirname(__file__), "chat_logs.jsonl")  # 对话日志
VISIT_LOG_FILE = os.path.join(os.path.dirname(__file__), "visit_logs.jsonl")  # 访问统计日志
DEEPSEEK_KEY = os.environ.get("DEEPSEEK_API_KEY", "")  # 从环境变量读取，不给前端暴露

# ============================================================
# 安全防护（2026-11-17）
# ============================================================
# 管理口令：保护提示词/日志/统计/索引等管理接口。
# 服务器 .env 配置 ADMIN_TOKEN；本机直连（无反向代理）视为开发环境放行；
# 服务器未配置口令时，对外部请求一律拒绝（fail-closed，宁可全拦不留裸奔）。
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")

# 聊天限流：公开聊天接口防被当免费大模型白嫖（2026-10-24 出现过 Tor 出口薅 API）
CHAT_RATE_LIMITS = {}   # ip -> [请求时间...]
CHAT_WINDOW_SEC = 600   # 10 分钟窗口
CHAT_WINDOW_MAX = 12    # 窗口内最多 12 次
CHAT_DAY_MAX = 120      # 每天最多 120 次


def _is_local_ip(ip):
    return ip in ("127.0.0.1", "::1", "localhost")


def require_admin(request):
    """校验管理口令。返回 None 表示通过，否则返回应直接返回的 Response。"""
    ip = get_client_ip(request)
    if _is_local_ip(ip):
        return None
    if not ADMIN_TOKEN:
        return JSONResponse({"error": "服务端未配置管理口令"}, status_code=403)
    if request.headers.get("x-admin-token", "") != ADMIN_TOKEN:
        return JSONResponse({"error": "管理口令无效"}, status_code=401)
    return None


def chat_rate_ok(ip):
    """聊天限流：滑动窗口 + 每日上限。返回 True 放行，False 拒绝。"""
    now = datetime.now()
    day_hits = [t for t in CHAT_RATE_LIMITS.get(ip, []) if (now - t).total_seconds() < 86400]
    window_hits = [t for t in day_hits if (now - t).total_seconds() < CHAT_WINDOW_SEC]
    if len(window_hits) >= CHAT_WINDOW_MAX or len(day_hits) >= CHAT_DAY_MAX:
        CHAT_RATE_LIMITS[ip] = day_hits
        return False
    day_hits.append(now)
    CHAT_RATE_LIMITS[ip] = day_hits
    if len(CHAT_RATE_LIMITS) > 10000:   # 防内存膨胀
        CHAT_RATE_LIMITS.clear()
    return True

# ============================================================
# System Prompt —— Agent 人格定义
# ============================================================
# ---- System Prompt 管理 ----
PROMPT_FILE = os.path.join(os.path.dirname(__file__), "system_prompt.txt")

def load_system_prompt():
    """从文件读取 System Prompt，文件不存在则返回默认值"""
    try:
        if os.path.exists(PROMPT_FILE):
            with open(PROMPT_FILE, "r", encoding="utf-8") as f:
                content = f.read().strip()
            if content:
                return content
    except Exception as e:
        print(f"[prompt] 读取失败: {e}")
    return "你是张强的数字分身。基于知识库内容回答问题。如果知识库中没有相关信息，坦诚说明。"

def save_system_prompt(text):
    """保存 System Prompt 到文件"""
    with open(PROMPT_FILE, "w", encoding="utf-8") as f:
        f.write(text.strip())

# 启动时打印 Prompt 前 80 字
_prompt = load_system_prompt()
print(f"📝 System Prompt: {_prompt[:80]}...")

# ---- 对话日志 ----
def log_conversation(ip, session_id, question, answer, sources):
    """将一轮对话追加写入 JSONL 日志文件（一行一条 JSON）"""
    entry = {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ip": ip,
        "session": session_id,
        "question": question,
        "answer": answer,
        "sources": sources
    }
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[log error] {e}")


# ============================================================
# 初始化：TF-IDF 轻量检索
# ============================================================
from retriever import Retriever

retriever = Retriever()
print("📦 加载知识索引...")
try:
    retriever.load()
except Exception:
    print("   ⚠️  索引不存在，自动构建中...")
    import subprocess, sys
    result = subprocess.run(
        [sys.executable, os.path.join(os.path.dirname(__file__), "ingest.py")],
        capture_output=True, text=True, cwd=os.path.dirname(__file__)
    )
    if result.returncode == 0:
        retriever.load()
    else:
        print(f"   ❌ 自动构建失败: {result.stderr[:200]}")

# ============================================================
# FastAPI 应用
# ============================================================
app = FastAPI(title="张强数字分身 API", version="0.1")

# 允许前端跨域访问
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 对话历史（服务重启会清空，生产环境可换 Redis）
chat_histories: dict[str, list] = {}


# ---- 请求/响应模型 ----
class ChatRequest(BaseModel):
    message: str                     # 用户消息
    session_id: str = "default"      # 会话 ID（用于区分不同用户）


class ChatResponse(BaseModel):
    answer: str                      # Agent 回答
    sources: list[str] = []          # 引用了哪些知识来源


# ---- 核心：检索知识 ----
def search_knowledge(query: str, n: int = MAX_RETRIEVED, api_key: str = None):
    """两阶段检索：TF-IDF 粗筛 + DeepSeek 精排，返回 [(文本, 来源, 元数据), ...]"""
    return retriever.search(query, n=n, api_key=api_key)


# ---- 核心：生成回答 ----
def generate_answer(question: str, knowledge: list, history: list, api_key: str):
    """
    组装 Prompt → 调用 DeepSeek → 返回回答。
    """

    # 组装知识上下文（简洁格式，避免模型复述标记）
    knowledge_text = ""
    for i, item in enumerate(knowledge):
        text, source = item[0], item[1]
        knowledge_text += f"\n[参考{i+1} · {source}]\n{text}\n"

    # 组装对话历史
    history_text = ""
    for h in history:
        history_text += f"\n用户：{h['user']}\n张强：{h['agent']}\n"

    # ⚠️ 合并为一条 System 消息，避免多条 System 消息权重不确定
    system_content = load_system_prompt()
    system_content += "\n\n【知识库 — 严格基于以下内容回答。未提及的信息一律视为不存在。禁止编造。】"
    system_content += "\n⚠️ 禁止在回答中输出\"[参考N]\"等标记、禁止逐字复述知识片段原文。这些内容仅供你理解背景。"
    system_content += "\n\n【回答前自检】在回答工作经历类问题前，先在心里默念一遍你待过的所有公司：①北京瑞金麟 ②山东云医康 ③百度健康 ④GEO创业。然后在回答中逐一提到这四家公司，缺一不可。\n"
    system_content += knowledge_text

    if history_text:
        system_content += f"\n\n【对话历史 — 用于理解上下文和追问】\n{history_text}"

    # 构造消息 — 只有一条 System 消息
    # 工作经历类问题：用户消息前置公司列表，强制逐家枚举
    user_message = question
    career_kw = ['经验', '经历', '工作', '职业', '公司', '简历', '履历', '项目经历']
    if any(kw in question for kw in career_kw):
        user_message = '回答要求：逐一列出你工作过的全部4家公司（①北京瑞金麟 ②山东云医康 ③百度健康 ④GEO创业），然后展开。不得跳过、合并或省略任何一家。\n\n用户问题：' + question

    messages = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_message},
    ]

    # 调用 DeepSeek API
    req_body = {
        "model": "deepseek-v4-pro",
        "messages": messages,
        "temperature": 0.5,
        # 思考链（thinking）也占用 max_tokens 额度，1200 会导致长回答被中途截断，提到 4096
        "max_tokens": 4096,
        "thinking": {"type": "enabled"},
        "reasoning_effort": "high",
    }

    req = urllib.request.Request(
        DEEPSEEK_API,
        data=json.dumps(req_body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )

    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read())
            message = data["choices"][0]["message"]
            # 只取 content，reasoning_content（思考过程）不展示给用户
            answer = message.get("content", "")
            return answer
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        return f"[API 错误 {e.code}] {err_body[:300]}"
    except Exception as e:
        return f"[请求失败] {str(e)}"


# ---- API 端点 ----
@app.get("/")
def root():
    return {"ok": True, "status": "张强数字分身运行中", "chunks": len(retriever.chunks) if retriever.chunks else 0}


@app.post("/chat")
def chat(req: ChatRequest, request: Request):
    """聊天接口：接收问题，返回回答"""

    if not chat_rate_ok(get_client_ip(request)):
        return JSONResponse({"error": "请求过于频繁，请稍后再试"}, status_code=429)

    if not DEEPSEEK_KEY:
        return ChatResponse(answer="服务未配置 API Key，请联系站长。")

    if not retriever.chunks:
        return ChatResponse(answer="知识库为空，请先运行 ingest.py 导入知识")

    knowledge = search_knowledge(req.message, api_key=DEEPSEEK_KEY)
    session = req.session_id
    if session not in chat_histories:
        chat_histories[session] = []
    history = chat_histories[session]

    answer = generate_answer(req.message, knowledge, history, DEEPSEEK_KEY)

    history.append({"user": req.message, "agent": answer})
    if len(history) > MAX_HISTORY:
        history.pop(0)

    sources = [item[2].get("file", item[1]) for item in knowledge]

    # 记录日志
    client_ip = request.client.host if request.client else "unknown"
    log_conversation(client_ip, session, req.message, answer, sources)

    return ChatResponse(answer=answer, sources=sources)


# ---- 流式生成器 ----
def stream_deepseek(messages, api_key):
    """
    调用 DeepSeek 流式 API，逐块 yield 内容。
    DeepSeek 返回的是 SSE 格式：
      data: {"choices":[{"delta":{"content":"你好"}}]}
      data: [DONE]
    """
    parsed = urlparse(DEEPSEEK_API)
    conn = http.client.HTTPSConnection(
        parsed.netloc,
        context=ssl.create_default_context(),
        timeout=60
    )

    body = json.dumps({
        "model": "deepseek-v4-pro",
        "messages": messages,
        "temperature": 0.5,
        # 思考链也占额度：1200 会截断长回答（2026-10-18 线上「你的优势是什么」被砍断），提到 4096
        "max_tokens": 4096,
        "stream": True,
        "thinking": {"type": "enabled"},
        "reasoning_effort": "high",
    })

    try:
        conn.request("POST", parsed.path, body=body.encode("utf-8"), headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        })

        resp = conn.getresponse()

        # 检查 HTTP 状态码，非 200 时读取错误信息并抛出
        if resp.status != 200:
            err_body = resp.read().decode("utf-8", errors="replace")
            raise Exception(f"DeepSeek API 返回 {resp.status}: {err_body[:300]}")

        # 逐行读取 SSE 流
        for line in resp:
            line = line.decode("utf-8").strip()
            if not line.startswith("data: "):
                continue
            data = line[6:]  # 去掉 "data: " 前缀
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
                delta = obj["choices"][0].get("delta", {})
                # 推理过程（思考链）
                reasoning = delta.get("reasoning_content", "")
                if reasoning:
                    yield ("reasoning", reasoning)
                # 最终回答
                content = delta.get("content", "")
                if content:
                    yield ("content", content)
            except (json.JSONDecodeError, KeyError, IndexError):
                pass
    except Exception as e:
        # 将异常作为错误事件 yield 出去，前端可以展示
        yield ("error", str(e))
    finally:
        conn.close()


@app.post("/chat/stream")
def chat_stream(req: ChatRequest, request: Request):
    """流式聊天接口：逐字返回回答"""

    if not chat_rate_ok(get_client_ip(request)):
        return JSONResponse({"error": "请求过于频繁，请稍后再试"}, status_code=429)

    if not DEEPSEEK_KEY:
        return StreamingResponse(
            iter([f"data: {json.dumps({'type': 'error', 'error': '服务未配置 API Key，请联系站长。'}, ensure_ascii=False)}\n\n"]),
            media_type="text/event-stream"
        )

    if not retriever.chunks:
        return StreamingResponse(
            iter([f"data: {json.dumps({'type': 'error', 'error': '知识库为空，请先运行 ingest.py'}, ensure_ascii=False)}\n\n"]),
            media_type="text/event-stream"
        )

    knowledge = search_knowledge(req.message, api_key=DEEPSEEK_KEY)
    client_ip = request.client.host if request.client else "unknown"

    # 组装 Prompt（合并为一条 System 消息，避免多条 System 消息权重不确定）
    knowledge_text = ""
    for i, item in enumerate(knowledge):
        text, source = item[0], item[1]
        knowledge_text += f"\n[参考{i+1} · {source}]\n{text}\n"

    # 对话历史
    session = req.session_id
    if session not in chat_histories:
        chat_histories[session] = []
    history = chat_histories[session]

    history_text = ""
    for h in history:
        history_text += f"\n用户：{h['user']}\n张强：{h['agent']}\n"

    # 合并为一条 System 消息
    system_content = load_system_prompt()
    system_content += "\n\n【知识库 — 严格基于以下内容回答。未提及的信息一律视为不存在。禁止编造。】"
    system_content += "\n⚠️ 禁止在回答中输出\"[参考N]\"等标记、禁止逐字复述知识片段原文。这些内容仅供你理解背景。"
    system_content += "\n\n【回答前自检】在回答工作经历类问题前，先在心里默念一遍你待过的所有公司：①北京瑞金麟 ②山东云医康 ③百度健康 ④GEO创业。然后在回答中逐一提到这四家公司，缺一不可。\n"
    system_content += knowledge_text

    if history_text:
        system_content += f"\n\n【对话历史 — 用于理解上下文和追问】\n{history_text}"

    # 工作经历类问题：用户消息前置公司列表，强制逐家枚举
    user_message = req.message
    career_kw = ['经验', '经历', '工作', '职业', '公司', '简历', '履历', '项目经历']
    if any(kw in req.message for kw in career_kw):
        user_message = '回答要求：逐一列出你工作过的全部4家公司（①北京瑞金麟 ②山东云医康 ③百度健康 ④GEO创业），然后展开。不得跳过、合并或省略任何一家。\n\n用户问题：' + req.message

    messages = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_message},
    ]

    # 整理来源
    sources = [item[2].get("file", item[1]) for item in knowledge]

    # 流式生成
    def generate():
        full_answer = ""

        # 先发送来源信息
        yield f"data: {json.dumps({'type': 'sources', 'sources': sources}, ensure_ascii=False)}\n\n"

        try:
            for chunk_type, chunk_text in stream_deepseek(messages, DEEPSEEK_KEY):
                if chunk_type == "error":
                    # 流式调用出错，直接返回错误
                    yield f"data: {json.dumps({'type': 'error', 'error': chunk_text}, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                    return
                if chunk_type == "content":
                    full_answer += chunk_text
                yield f"data: {json.dumps({'type': chunk_type, 'content': chunk_text}, ensure_ascii=False)}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'error': str(e)}, ensure_ascii=False)}\n\n"

        # 保存对话历史
        if full_answer.strip():
            history.append({"user": req.message, "agent": full_answer.strip()})
            if len(history) > MAX_HISTORY:
                history.pop(0)
            # 记录日志
            log_conversation(client_ip, req.session_id, req.message, full_answer.strip(), sources)

        yield "data: [DONE]\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


# ---- System Prompt 管理 ----
class PromptUpdate(BaseModel):
    content: str

@app.get("/system-prompt")
def get_prompt(request: Request):
    """获取当前 System Prompt（需管理口令）"""
    err = require_admin(request)
    if err:
        return err
    return {"content": load_system_prompt()}

@app.post("/system-prompt")
def update_prompt(req: PromptUpdate, request: Request):
    """更新 System Prompt（动态生效，无需重启；需管理口令）"""
    err = require_admin(request)
    if err:
        return err
    save_system_prompt(req.content)
    return {"ok": True, "length": len(req.content)}


# ---- 索引热重载 ----
@app.post("/reload-index")
def reload_index(request: Request):
    """热重载 TF-IDF 索引（知识库更新后调用，无需重启服务；需管理口令）"""
    err = require_admin(request)
    if err:
        return err
    try:
        before = len(retriever.chunks) if retriever.chunks else 0
        retriever.load()
        after = len(retriever.chunks)
        print(f"   🔄 索引热重载: {before} → {after} 个切片")
        return {"ok": True, "chunks_before": before, "chunks_after": after}
    except Exception as e:
        print(f"   ❌ 索引重载失败: {e}")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# ---- 日志查看 ----
@app.get("/chat/logs")
def view_logs(request: Request, limit: int = 50):
    """查看最近的对话日志（需管理口令）"""
    err = require_admin(request)
    if err:
        return err
    logs = []
    try:
        if os.path.exists(LOG_FILE):
            with open(LOG_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            logs.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        # 返回最近的 N 条（倒序）
        return JSONResponse({"total": len(logs), "logs": logs[-limit:][::-1]})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ---- 访问统计（2026-11-14）----
# 前端页面加载时用 sendBeacon 打一个点，这里记录「时间 + IP + 页面 + 来源 + 浏览器」。
# 自建轻量统计：不依赖第三方服务，不采集任何访客身份信息。
def get_client_ip(request):
    """取真实访客 IP：nginx 会把真实 IP 放进 X-Forwarded-For / X-Real-IP"""
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    xri = request.headers.get("x-real-ip", "")
    if xri:
        return xri.strip()
    return request.client.host if request.client else "unknown"


# 常见爬虫 / 脚本 UA 特征（小写匹配）
BOT_UA_PATTERNS = (
    "bot", "spider", "crawl", "slurp", "bingpreview", "headless",
    "python-requests", "python-urllib", "curl/", "wget", "go-http-client",
    "okhttp", "scrapy", "httpclient", "node-fetch", "axios",
    "facebookexternalhit", "telegrambot", "whatsapp", "semrush", "ahrefs",
    "dotbot", "yandex", "baiduspider", "sogou", "yisou", "360spider",
    "bytespider", "applebot", "petalbot", "gptbot", "ccbot", "claudebot",
    "perplexity", "amazonbot", "mj12bot", "dataforseo", "uptime", "pingdom",
    "lighthouse", "phantomjs", "selenium", "censys",
)
BROWSER_UA_MARKS = ("mozilla/", "chrome/", "safari/", "firefox/", "edg/", "crios/", "fxios/")


def classify_visitor(ua, request=None):
    """判断访客类型：human（真人）/ bot（爬虫）/ unknown（无法判断）

    两层判断（2026-11-14）：
    1) UA 命中已知爬虫/脚本特征，或根本没有 UA → bot
    2) UA 像真实浏览器时，再看请求头：真实浏览器执行 JS 打点会自动带
       Sec-Fetch-* / Accept-Language；脚本伪造 UA 容易，伪造整套浏览器请求头很难。
       带这些头 → human，不带 → unknown
    老日志没存 kind，读取时只用 UA 兜底（浏览器 UA 视为 human）
    """
    ua_l = (ua or "").lower().strip()
    if not ua_l:
        return "bot"
    if any(p in ua_l for p in BOT_UA_PATTERNS):
        return "bot"
    if not any(m in ua_l for m in BROWSER_UA_MARKS):
        return "bot"
    if request is None:
        return "human"
    if request.headers.get("sec-fetch-site") or request.headers.get("accept-language"):
        return "human"
    return "unknown"


@app.post("/visit")
async def record_visit(request: Request):
    """记录一次页面访问

    注意：sendBeacon 发字符串时 Content-Type 是 text/plain（浏览器视为简单请求，不触发预检），
    所以这里手动解析 body，兼容 text/plain 与 application/json 两种来源。
    """
    path = "/"
    try:
        raw = await request.body()
        if raw:
            data = json.loads(raw.decode("utf-8", "ignore"))
            if isinstance(data, dict):
                path = str(data.get("path") or "/")[:200]
    except Exception:
        pass

    ua = request.headers.get("user-agent", "")
    entry = {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ip": get_client_ip(request),
        "path": path,
        "referer": request.headers.get("referer", "")[:300],
        "ua": ua[:400],
        "kind": classify_visitor(ua, request),  # human / bot / unknown
    }
    try:
        with open(VISIT_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[visit] 写入失败: {e}")
    return {"ok": True}


@app.get("/visit/stats")
def visit_stats(request: Request, start: str = "", end: str = "", kind: str = "all", limit: int = 100):
    """访问统计：支持日期范围 + 访客类型筛选（需管理口令）

    start / end：YYYY-MM-DD，不传默认近 30 天
    kind：all / human / bot / unknown
    """
    err = require_admin(request)
    if err:
        return err
    logs = []
    try:
        if os.path.exists(VISIT_LOG_FILE):
            with open(VISIT_LOG_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        logs.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

    # 老日志没有 kind 字段，读取时用 UA 兜底补齐
    for item in logs:
        if not item.get("kind"):
            item["kind"] = classify_visitor(item.get("ua", ""))

    today = datetime.now().date()
    start = (start or (today - timedelta(days=29)).strftime("%Y-%m-%d"))[:10]
    end = (end or today.strftime("%Y-%m-%d"))[:10]

    def in_range(x):
        d = (x.get("time") or "")[:10]
        return bool(d) and start <= d <= end

    ranged = [x for x in logs if in_range(x)]
    filtered = [x for x in ranged if kind == "all" or x.get("kind") == kind]

    # 按天聚合：views 浏览量 / ips 去重访客 / human·bot 分类计数
    by_day = {}
    for item in filtered:
        d = item["time"][:10]
        b = by_day.setdefault(d, {"views": 0, "ips": set(), "human": 0, "bot": 0})
        b["views"] += 1
        b["ips"].add(item.get("ip", ""))
        if item.get("kind") == "human":
            b["human"] += 1
        elif item.get("kind") == "bot":
            b["bot"] += 1

    # 范围 ≤ 90 天时补零保证趋势连续；更大范围只返回有数据的日期
    try:
        d0 = datetime.strptime(start, "%Y-%m-%d").date()
        d1 = datetime.strptime(end, "%Y-%m-%d").date()
        span = (d1 - d0).days
    except Exception:
        span = 9999
    if 0 <= span <= 90:
        days = []
        cur = d0
        while cur <= d1:
            ds = cur.strftime("%Y-%m-%d")
            b = by_day.get(ds, {"views": 0, "ips": set(), "human": 0, "bot": 0})
            days.append({"date": ds, "views": b["views"], "uv": len(b["ips"]),
                         "human": b["human"], "bot": b["bot"]})
            cur += timedelta(days=1)
    else:
        days = [
            {"date": d, "views": by_day[d]["views"], "uv": len(by_day[d]["ips"]),
             "human": by_day[d]["human"], "bot": by_day[d]["bot"]}
            for d in sorted(by_day.keys())
        ]

    # 页面排行
    path_count = {}
    for item in filtered:
        p = item.get("path") or "/"
        path_count[p] = path_count.get(p, 0) + 1
    paths = [{"path": k, "views": v} for k, v in sorted(path_count.items(), key=lambda x: -x[1])[:8]]

    return JSONResponse({
        "start": start,
        "end": end,
        "kind": kind,
        "views": len(filtered),
        "uv": len(set(x.get("ip", "") for x in filtered)),
        # 真人/爬虫数量始终按日期范围统计（不受类型筛选影响），方便对比
        "human_views": sum(1 for x in ranged if x.get("kind") == "human"),
        "bot_views": sum(1 for x in ranged if x.get("kind") == "bot"),
        "unknown_views": sum(1 for x in ranged if x.get("kind") == "unknown"),
        "all_total": len(logs),
        "days": days,
        "paths": paths,
        "recent": filtered[-limit:][::-1],
    })


# ---- 文章分析（服务器版管理后台用） ----
# 与本地 proxy.py /analyze、Vercel api/analyze.js 行为一致：
# 接收 OpenAI 格式（api_key + model + messages），转发 DeepSeek，原样返回
class AnalyzeRequest(BaseModel):
    api_key: str = ""
    model: str = "deepseek-chat"
    messages: list = []

@app.post("/analyze")
def analyze(req: AnalyzeRequest, request: Request):
    """转发文章分析请求到 DeepSeek。api_key 优先取请求体，回退服务器环境变量。（需管理口令）"""
    err = require_admin(request)
    if err:
        return err
    api_key = (req.api_key or "").strip() or DEEPSEEK_KEY
    if not api_key:
        return JSONResponse(
            {"error": "缺少 api_key（请在管理后台设置或配置环境变量 DEEPSEEK_API_KEY）"},
            status_code=400,
        )

    payload = {"model": req.model, "messages": req.messages}

    try:
        http_req = urllib.request.Request(
            DEEPSEEK_API,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
        )
        with urllib.request.urlopen(http_req) as resp:
            resp_body = resp.read()
            return JSONResponse(json.loads(resp_body), status_code=resp.status)
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        return JSONResponse({"error": err_body[:500]}, status_code=e.code)
    except Exception as e:
        return JSONResponse({"error": f"分析失败: {str(e)}"}, status_code=500)


# ---- 服务器 Key 配置（O 端远程配置，Key 不经对话） ----
ENV_FILE = os.path.join(os.path.dirname(__file__), ".env")

class ServerKeyRequest(BaseModel):
    api_key: str = ""

@app.get("/server-key")
def get_server_key_status(request: Request):
    """只返回是否已配置，绝不返回 Key 本身。供管理后台显示状态。（需管理口令）"""
    err = require_admin(request)
    if err:
        return err
    return {"configured": bool(DEEPSEEK_KEY)}

@app.post("/server-key")
def set_server_key(req: ServerKeyRequest, request: Request):
    """O 端配置服务器 DeepSeek Key：
    首次配置（当前无 Key）→ 写入 .env 并热更新内存，数字分身立即可用；
    已有 Key → 拒绝覆盖，防止接口被他人滥用篡改（更换需 SSH 修改 .env）。"""
    global DEEPSEEK_KEY

    api_key = (req.api_key or "").strip()
    if not api_key:
        return JSONResponse({"error": "Key 不能为空"}, status_code=400)

    if DEEPSEEK_KEY:
        return JSONResponse(
            {"error": "服务器 Key 已配置，本次未改动（如需更换请 SSH 修改 .env 后重启服务）", "already_set": True},
            status_code=403,
        )

    try:
        with open(ENV_FILE, "w", encoding="utf-8") as f:
            f.write(f"DEEPSEEK_API_KEY={api_key}\n")
        os.chmod(ENV_FILE, 0o600)  # 仅属主可读写
        DEEPSEEK_KEY = api_key  # 热更新，无需重启
        print("[server-key] Key 已通过管理后台写入 .env 并生效")
        return {"ok": True, "message": "Key 已保存并生效，数字分身立即可用"}
    except Exception as e:
        return JSONResponse({"error": f"保存失败: {str(e)}"}, status_code=500)


# ============================================================
# 启动
# ============================================================
if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    print("\n" + "=" * 60)
    print("🏠 张强数字分身 API 启动")
    print(f"   地址: http://0.0.0.0:{port}")
    print(f"   文档: http://0.0.0.0:{port}/docs")
    print(f"   聊天: POST http://0.0.0.0:{port}/chat")
    print("=" * 60 + "\n")
    uvicorn.run(app, host="0.0.0.0", port=port)
