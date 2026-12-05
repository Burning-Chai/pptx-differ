FROM python:3.12-slim

# LibreOffice + pdftoppm (poppler-utils) のインストール
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        libreoffice-impress \
        poppler-utils \
        fonts-noto-cjk \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# 非 root ユーザー
RUN useradd -m appuser
WORKDIR /app

# Python 依存
COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ソースコード
COPY backend/ ./backend/
COPY frontend/ ./frontend/

# tmp ディレクトリの権限
RUN mkdir -p /tmp/.config && chown -R appuser:appuser /tmp/.config

USER appuser

WORKDIR /app/backend

EXPOSE 19481

# Hypercorn は h2c（暗号化なしの HTTP/2）を受けられる. Cloud Run のエンドツーエンド HTTP/2 で
# リクエストサイズの上限（HTTP/1 では 32MiB）を外すために使う. Cloud Run は PORT を渡してくる
ENV PORT=19481
CMD ["sh", "-c", "exec hypercorn main:app --bind 0.0.0.0:${PORT} ${HYPERCORN_FLAGS}"]
