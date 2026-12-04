---
title: TG AI Bot
emoji: 🤖
colorFrom: blue
colorTo: green
sdk: docker
app_port: 7860
pinned: false
---

##认准TG:@momonb8
# Telegram AI 聊天机器人（OpenAI 兼容接口）

> 上面这段 YAML 是 **Hugging Face Spaces 必需的元数据**（`sdk: docker` 让平台按 Dockerfile 构建，
> `app_port: 7860` 告诉它流量转发到哪个端口）。部署到 VPS / Render 时这段不影响使用。
> 密钥**不要**写在这里，放 Space 的 Settings → Variables and secrets。

长轮询方案：**不需要公网 IP、不需要域名、不需要开端口、不需要 webhook**。
你只要给它一个能出网的运行环境 + 4 个配置值，就能在 Telegram 里聊天。

- 纯 Python 标准库实现，**零第三方依赖**，`pip install` 都不用跑
- 单聊直接回；群聊按 @提及 / 回复 触发（可配）
- 按 `chat_id` 维护多轮上下文，带轮数 + 字符数 + 空闲过期上限
- 网络异常 / 401 / 404 / 429 / 5xx / 超时 全部翻译成可读中文回复并写日志
- key 只放 `.env`，`.gitignore` 已排掉，代码里没有任何密钥

---

## 0. 先拿 bot token（1 分钟）

1. Telegram 里搜 **@BotFather**（认准带蓝色勾的那个，别的都是山寨）→ 点 Start
2. 发送 `/newbot`
3. 依次回两个名字：
   - **显示名**：随便写，比如 `我的小助手`
   - **用户名**：必须唯一、必须以 `bot` 结尾，比如 `momo_ai_chat_bot`
4. BotFather 回你一段：

   ```
   Use this token to access the HTTP API:
   1234567890:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
   ```

   这串就是 `TELEGRAM_BOT_TOKEN`。**别发到公开群里，泄露了等于别人能冒充你的 bot**。
5. 顺手再做两件（可选但建议）：
   - `/setdescription` 写一句机器人简介
   - `/setcommands` 粘贴：

     ```
     reset - 清空当前对话上下文
     help - 显示使用说明
     whoami - 显示当前 chat_id
     ```
6. **进群前先私聊它发一句**，让它初始化；再把它拉进群（或群设置里加成员），
   在群里 @它 或回复它的消息即可对话。

> 想取消群里的 @ 限制？把 `GROUP_TRIGGER` 改成 `always`，群里所有消息都会回（建议只在私用小群这么做）。

---

## 1. 选运行环境（你问的重点）

机器人默认是**长轮询客户端**，只做出站 HTTPS 请求，所以随便放哪都行；也可以用 **webhook 模式**挂到网站服务器（见 3.5 节）。按手上有什么选：

| 环境 | 适合谁 | 优点 | 注意 |
|---|---|---|---|
| **VPS / 云服务器**（Ubuntu 22.04，1 核 512M 够） | 想 24 小时在线 | 最稳，开机自启 + 崩溃自动重启 | 需要能访问 `api.telegram.org`（国内机器要配代理） |
| **已有网站服务器**（nginx/caddy） | 想挂在现有站点下 | 复用现成域名和证书，走 webhook | 见 3.5 节配置反代 |
| **Docker / docker compose** | 已有 Docker 的机器 / NAS | 一条命令起，环境隔离 | 同上 |
| **任何免费 PaaS / 容器托管**（把仓库推上去） | 不想管服务器 | 免运维 | 有些平台限制出站长连接时长，本项目轮询 25s，一般没问题 |
| **Termux（安卓手机）** | 只有手机 | 不需要 root，跟本项目同为 aarch64 | 需要在 Termux 里 `pkg install python`；手机锁屏可能被系统杀，需关掉电池优化 |
| **Pydroid 3（安卓手机）** | 手机用户 | 直接点运行 | 前台运行，切后台久了会被系统冻结 |

**关于本机风险**：如果你不想在这台手机上跑，推荐顺序是
**VPS（最省心）→ 已有网站服务器(webhook) → Docker → 免费容器平台 → Termux**。
本项目不读写任何系统位置、不装系统包、不需要 root，跑在容器里是最干净的选择。

> ⚠️ 和 proot 无关：本项目**不需要 proot / chroot / 任何 Linux 兼容层**，纯 Python 标准库，
> 所以即使 KAI 内置的 Ubuntu（proot）起不来，也不影响部署——换到 VPS / 容器里跑就行。

---

## 2. 部署（三种任选）

### 2A. VPS 直跑（推荐）

```bash
# 1) 拿到文件（把整个 TGbot 目录传上去即可，例如 scp -r）
scp -r TGbot/ user@your-vps:/opt/tgbot

# 2) 装 Python（一般已自带）
ssh user@your-vps
sudo apt update && sudo apt install -y python3
python3 -V            # 需要 >= 3.8

# 3) 填配置
cd /opt/tgbot
cp .env.example .env
nano .env             # 填 4 个必填项，见下面第 3 节
chmod 600 .env        # 只有自己能读

# 4) 自检（强烈建议先跑）
python3 bot.py --check

# 5) 启动
python3 bot.py                       # 前台跑，看到 "开始长轮询" 即成功
./start.sh bg                        # 或后台跑，日志在 logs/bot.log
```

**开机自启 + 崩溃自动重启**（systemd）：用同目录的 `tgbot.service`，文件末尾写了安装命令。

### 2B. Docker

```bash
cd TGbot
cp .env.example .env && nano .env     # 填配置
mkdir -p logs data
docker compose up -d --build
docker compose logs -f                # 看日志
```

`.env` 是**运行时注入**的，不会打进镜像。

### 2C. Termux（安卓手机，不用 root）

```bash
pkg update && pkg install -y python
cd ~/TGbot        # 或用 termux-setup-storage 后 cd /sdcard/Download/TGbot
cp .env.example .env && nano .env
python bot.py --check
python bot.py
```

想让它在后台常驻：`nohup python bot.py >> logs/bot.log 2>&1 &`，
并在系统设置里把 Termux 的电池优化关掉（否则息屏会被杀）。
`termux-wake-lock` 也能帮忙保活。

---

## 3. 配置（只填这 4 个）

`.env` 里必填项：

```ini
TELEGRAM_BOT_TOKEN=1234567890:AAHxxxxxxxxxxxxxxxx
AI_BASE_URL=https://你的服务商域名/v1        # 三种写法都行，程序自动补 /chat/completions
AI_API_KEY=sk-xxxxxxxxxxxx
AI_MODEL=服务商给的模型名
```

`AI_BASE_URL` 归一化规则（自动处理，不用你自己拼）：

| 你填 | 实际请求 |
|---|---|
| `https://api.x.com` | `https://api.x.com/v1/chat/completions` |
| `https://api.x.com/v1` | `https://api.x.com/v1/chat/completions` |
| `https://api.x.com/v1/chat/completions` | 原样使用 |

常用可选项：

```ini
AI_SYSTEM_PROMPT=你是一个乐于助人的中文助理，回答简洁准确。
GROUP_TRIGGER=both     # mention / reply / both / always
MAX_TURNS=8            # 保留几轮上下文
MAX_CHARS=6000         # 上下文总字符上限
CONTEXT_TTL=3600       # 空闲 1 小时后自动清空
ALLOWED_CHAT_IDS=      # 填了就只服务这些 chat_id，防止别人白嫖你的额度
AI_TIMEOUT=60
AI_RETRIES=2
LOG_LEVEL=INFO
LOG_FILE=logs/bot.log
```

### 访问控制（只允许私聊 + 特定群）

用 `CHAT_SCOPE` 控制机器人能被谁用，三档：

| `CHAT_SCOPE` | 私聊 | 群聊 |
|---|---|---|
| `all`（默认） | ✅ | ✅ 所有群 |
| `private` | ✅ | ❌ 全部忽略 |
| `private+groups` | ✅ | ⚠️ **只放行 `ALLOWED_GROUP_IDS` 里的群** |

你要的效果（仅私聊 + 指定群）就是：

```ini
CHAT_SCOPE=private+groups
ALLOWED_GROUP_IDS=-1001234567890 -1009876543210   # 空格或逗号分隔
```

白名单外的群，机器人**完全不看**（连日志都只记一条"不在白名单"），不会消耗 AI 额度。

**怎么拿群的 chat_id**：

```bash
# 1) 把机器人拉进群
# 2) 在群里 @它 发一句话（否则它收不到该群的 update）
# 3) 运行：
python3 bot.py --ids
```

输出形如：

```
chat_id=-1001234567890  type=supergroup  title=我的测试群  text=@your_bot hi
```

把 `chat_id` 那串（含负号）填进 `ALLOWED_GROUP_IDS`，重启即可。

要点：
- 超级群 id 通常是 `-100` 开头，普通群是负数，私聊是正数。
- `ALLOWED_GROUP_IDS` 留空 + `private+groups` ⇒ 群消息**全部拒绝**（等同仅私聊），这是安全的降级，不会误放行。
- `ALLOWED_CHAT_IDS` 是**额外**的总闸（可选）：填了以后所有会话都必须在里面，优先级最高。
- 群白名单管的是"这个群能不能用"，`GROUP_TRIGGER` 管的是"群里哪句话才触发"，两者独立、同时生效。

其余可选项（`.env.example` 里都有注释）：`TG_PARSE_MODE`（留空 = 纯文本，最稳）、
`AI_EXTRA_JSON`（透传额外参数，如 `{"top_p":0.9}`）、`STATE_FILE`（offset 落盘路径）。
`AI_TEMPERATURE` 代码只做数字校验，语义范围以服务商为准（OpenAI 系通常 0~2）。

`.env` 优先级低于真实环境变量，方便用 `docker compose` 或 systemd 注入。

---

## 3.5 部署到网站/服务器（webhook 模式）

前面第 2 节是**长轮询**：程序主动去 Telegram 拉消息，不需要公网 IP，适合本地和内网。
但你不想跑在自己电脑上，要挂到网站服务器——那就用 **webhook**：Telegram 主动 POST 到你给的
HTTPS 地址。

### 两种模式对比

| | 长轮询 `python3 bot.py` | webhook `python3 bot.py --webhook` |
|---|---|---|
| 公网 IP / 域名 | 不需要 | **必须有，且是 https**（或 80/88/8443 端口） |
| 端口 | 不占端口 | 要监听一个端口（默认 8080） |
| 适合 | 本机、内网、临时测试 | VPS、网站服务器、容器平台 |
| 进程崩溃后 | 重启继续拉 | 期间 Telegram 会重投/积压 |

> Telegram 只往 **https** 或 **80/443/88/8443** 这几个端口投递。所以生产环境标准做法是：
> 程序监听 `127.0.0.1:8080`，前面用 nginx/caddy 做 HTTPS 反代。**不要**把 Python 直接暴露在公网 8080。

### 方式 A：nginx 反代（最常见）

`.env`：

```ini
WEBHOOK_BASE_URL=https://bot.你的域名.com
WEBHOOK_PATH=/hook
WEBHOOK_LISTEN_HOST=127.0.0.1
WEBHOOK_LISTEN_PORT=8080
WEBHOOK_SECRET=随便一串随机字符（建议填）
```

nginx（证书可用 certbot 申请）：

```nginx
server {
    listen 443 ssl http2;
    server_name bot.你的域名.com;

    ssl_certificate     /etc/letsencrypt/live/bot.你的域名.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/bot.你的域名.com/privkey.pem;

    location /hook {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_http_version 1.1;
    }
}
```

启动：

```bash
python3 bot.py --webhook      # 会自己调用 setWebhook 注册，然后开始收消息
```

### 方式 B：Caddy（自动 HTTPS，最省事）

```caddyfile
bot.你的域名.com {
    reverse_proxy /hook 127.0.0.1:8080
}
```

Caddy 会自动申请并续期证书，不用自己搞 certbot。

### 方式 C：已有网站，只想挂个子路径

比如站点是 `https://example.com`，想用 `https://example.com/tg/webhook`：

```ini
WEBHOOK_BASE_URL=https://example.com
WEBHOOK_PATH=/tg/webhook
```

nginx 里对应加一个 `location /tg/webhook { proxy_pass ... }` 即可。

### 手动注册 / 注销 webhook

```bash
python3 bot.py --set-webhook      # 只注册（服务由你自己托管时用）
python3 bot.py --delete-webhook   # 注销，切回长轮询
```

⚠️ **webhook 和长轮询不能同时用**：注册了 webhook 后再跑 `python3 bot.py`（长轮询）会报 `409 Conflict`。
要切回长轮询，先 `--delete-webhook`。

### systemd 开机自启（webhook 模式）

把 `tgbot.service` 里的 `ExecStart` 改成：

```ini
ExecStart=/usr/bin/python3 /opt/tg-bot/bot.py --webhook
```

然后：

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now tgbot
sudo journalctl -u tgbot -f      # 看日志
```

### 安全建议

- **`WEBHOOK_SECRET` 是必填项**（不填直接拒绝启动）：填了之后 Telegram 每个请求都带
  `X-Telegram-Bot-Api-Secret-Token`，不匹配直接 403。不填的话，任何人只要猜到路径
  就能伪造 POST 让机器人回消息、白嫖你的 AI 额度。
  生成方式：`openssl rand -hex 24`。
- 程序默认只监听 `127.0.0.1`，别改成 `0.0.0.0` 直接对公网（除非你确定前面有防火墙）。
- webhook 内置了防重放：同一 `update_id` 只会处理一次（记住最近 2048 条），
  重复投递不会重复计费。
- 请求体上限 1MB，超过返回 413，避免被超大 body 打爆内存。
- `ALLOWED_GROUP_IDS` + `CHAT_SCOPE` 是防止别人拉你的机器人进群白嫖额度的第一道闸。

---

## 4. 命令与验收

| 命令 | 作用 |
|---|---|
| `python3 bot.py --check` | 自检：校验配置 → 调 `getMe` 验 token → 发一次真实 AI 请求验接口 |
| `python3 bot.py --ids` | 抓最近消息，打印 chat_id（配白名单用，同 `--dump-updates`） |
| `python3 bot.py` | 启动（长轮询模式） |
| `python3 bot.py --webhook` | 启动（webhook 模式，网站/服务器用） |
| `python3 bot.py --set-webhook` | 只注册 webhook |
| `python3 bot.py --delete-webhook` | 注销 webhook，切回长轮询 |
| `./start.sh bg` / `stop` / `status` | 后台启动 / 停止 / 查状态 |

`--check` 全部通过时输出：

```
[PASS] Telegram token 有效：@your_bot (id=123456)
[PASS] AI 接口可用：在的（2.3s）
结果：全部通过。可以启动：python3 bot.py
```

**Telegram 里怎么验收**：
1. 私聊机器人发「你好」→ 收到 AI 回复 ✅
2. 把机器人拉进群 → 群里发 `@你的bot名 你好` → 收到回复 ✅
3. 群里发普通消息（不 @）→ 不回复（`GROUP_TRIGGER=both` 时的预期行为）
4. 发 `/reset` → 回复「已清空本对话的上下文」

---

## 5. 常见问题排查

### 依赖缺失
本项目**零第三方依赖**，只要 `python3 -V` 是 3.8+ 就能跑。
真报 `No module named xxx`，说明你跑了别的脚本；重装 Python 即可：
```bash
sudo apt install -y --reinstall python3      # Debian/Ubuntu
pkg install -y python                        # Termux
```

### token 错误
`python3 bot.py --check` 报 `[FAIL] Telegram token 校验失败：401 Unauthorized`：
- token 复制时漏了前缀数字或带了空格 → 重新从 BotFather 复制（`/mybots` → 选 bot → API Token）
- 用 `''` 把 token 包起来时引号没配对
- token 被 revoke 过 → BotFather `/revoke` 之后要换新的
- 报 `404 Not Found` → token 格式错（少了 `:` 或中间的数字）

### 网络不通
| 现象 | 判断 | 处理 |
|---|---|---|
| `--check` 卡住几十秒然后 timeout | 出站被墙/被限 | 国内 VPS 需配代理，见下 |
| `sockettimeout` / `URLError` | DNS 或防火墙 | `curl -m 10 https://api.telegram.org/` 试一下；不通就换机器或加代理 |
| Telegram 通但 AI 不通 | 服务商域名不通 | `curl -m 10 <AI_BASE_URL>/models` 手动试；换服务商或加代理 |
| 报 SSL 证书错误 | 容器缺 CA | `apt install -y ca-certificates`，或设 `TG_CA_FILE=/etc/ssl/certs/ca-certificates.crt` |

给整个进程配代理（HTTPS 出站全走代理）：
```bash
export HTTPS_PROXY=http://127.0.0.1:7890
export HTTP_PROXY=http://127.0.0.1:7890
python3 bot.py
```

### proot / 内置 Linux 不可用时怎么启动
本项目**完全不依赖 proot**：

- **换环境跑**（首选）：VPS / Docker / Termux，见第 2 节
- **安卓上直接跑**：Termux 里 `pkg install python` 后 `python bot.py`（不需要 root、不需要 proot）
- **Pydroid 3**：打开 `bot.py` 直接点运行；把 `.env` 放同目录
- **任何在线 Python 环境**（如你手上有容器平台）：上传两个文件 + 设 4 个环境变量即可

> 只要 `python bot.py` 能打印出 `开始长轮询`，跟 proot 就没关系了。

### 其它高频
| 现象 | 原因 | 处理 |
|---|---|---|
| `409 Conflict` | 同一个 token 开了两个实例，或之前设过 webhook | 杀掉重复进程；`curl https://api.telegram.org/bot<token>/deleteWebhook` |
| `429 Too Many Requests` | 群聊太吵 / 你额度限流 | 已自动按 `retry_after` 等待重试；也可把群换成 `mention` 触发 |
| AI 回 `空内容` | `AI_MODEL` 名写错 | 用服务商的模型列表核对；有些站要 `gpt-4o` 而非 `gpt-4o-mini` |
| AI 回 `鉴权失败 401` | key 错 / 余额不足 | 登录服务商后台核对，充值后重启 |
| AI 回 `地址不存在 404` | base_url 拼错 | 按第 3 节表格改；确认服务商是否真的 OpenAI 兼容 |
| 群里 @ 了但没反应 | 用户名打错 / bot 未进群 / `GROUP_TRIGGER` 不匹配 | `/whoami` 看是否收到；`GROUP_TRIGGER=both` |
| 长回复被截断 | 单条上限 4096 | 已自动分段，无需处理 |
| 重启后重复回复旧消息 | `STATE_FILE` 不可写 | 确认目录可写；日志里会有一条 `状态文件写入失败` 警告 |

日志默认在终端，设了 `LOG_FILE=logs/bot.log` 就同时写文件（自动轮转 2MB×4）。

---

## 6. 目录结构

```
TGbot/
├── bot.py               # 全部逻辑（~900 行，纯标准库）
├── .env.example         # 配置模板（复制成 .env 再填）
├── .gitignore           # 排掉 .env / 日志 / 状态文件
├── requirements.txt     # 说明"无需第三方依赖"
├── start.sh             # 启动/自检/后台/停止 脚本
├── Dockerfile           # 容器镜像
├── docker-compose.yml   # 一条命令起容器
├── tgbot.service        # systemd 开机自启
├── README.md            # 本文
├── logs/                # 运行后生成
└── data/                # 容器挂载用（state.json）
```

## 7. 后续可加（当前没做，需要就说）
- 每日次数限额（防刷额度；会话白名单 `CHAT_SCOPE` + `ALLOWED_GROUP_IDS` 已实现）
- 语音转文字 / 图片理解（需多模态模型）
- `/model` 运行时切模型、多 bot 分流
- SQLite 持久化上下文（重启不丢历史）
- webhook 支持校验 Telegram IP 段（现在用 `WEBHOOK_SECRET` 头校验已够用）