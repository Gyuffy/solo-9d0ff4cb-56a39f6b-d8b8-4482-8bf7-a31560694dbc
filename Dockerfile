FROM python:3.11-slim

# 仅用 Python 标准库，无第三方依赖；镜像保持最小
WORKDIR /srv
COPY app/ ./app/

ENV HOST=0.0.0.0 \
    PORT=8000 \
    MAX_UPLOAD_MIB=384 \
    PYTHONUNBUFFERED=1

EXPOSE 8000

# 容器级健康检查，直接打服务自带的 /healthz
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"

CMD ["python", "-m", "app.server"]
