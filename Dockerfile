FROM python:3.12-slim

# 不装任何第三方包，镜像极小、构建快、无编译步骤
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# 拷贝代码（.env 由运行时注入，不打进镜像）
COPY bot.py ./
COPY requirements.txt ./
COPY .env.example ./

# Hugging Face Spaces 要求以 UID 1000 运行；本地/其它平台无影响
RUN mkdir -p /app/logs && chown -R 1000:1000 /app

USER 1000

# 各平台监听端口：
#   Hugging Face Spaces → 7860（默认，且必须监听 0.0.0.0）
#   Render / Railway    → 由 $PORT 注入，bot.py 已优先读 PORT
EXPOSE 7860

# MODE 控制启动方式：
#   webhook（默认）—— 需要公网 https，PaaS 部署用这个
#   run            —— 长轮询，需要能出网但不需要入站，VPS 用这个
ENV MODE=webhook

ENTRYPOINT ["sh", "-c", "if [ \"$MODE\" = \"run\" ]; then exec python3 -u bot.py; else exec python3 -u bot.py --webhook; fi"]

