FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md ./

RUN python -m pip install --upgrade pip \
    && python -m pip install "pycryptodomex>=3.20" "click>=8.0" "flask>=3.0" \
        "faster-whisper>=1.1.0" "silk-python>=0.2.0" "av<19"

COPY wecom_reader ./wecom_reader
RUN python -m pip install --no-deps .

EXPOSE 8765

CMD ["python", "-m", "wecom_reader.web", "--db-dir", "/data", "--decrypted-dir", "/app/wxwork_decrypted", "--media-dir", "/media", "--media-archive-dir", "/archive", "--host", "0.0.0.0", "--port", "8765"]
