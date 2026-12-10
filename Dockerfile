FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BOT_DATA_DIR=/app/data

WORKDIR /app

# Минимальные системные пакеты для PyMuPDF/ONNX (libgomp1 нужен onnxruntime) и сетевых сертификатов
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt requirements-bot.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-bot.txt \
    && python -c "import onnxruntime, chromadb, pymupdf, aiogram"

# Копируем только рабочий код (секреты .env исключены в .dockerignore и передаются через env_file)
COPY common.py state.py agent_graph.py arxiv_searcher.py reliability_rag.py verifier_api.py synthesizer.py bot.py ./

RUN useradd -m -u 1000 papertrace \
    && mkdir -p /app/data /app/downloaded_pdfs /home/papertrace/.cache/chroma \
    && chown -R papertrace:papertrace /app /home/papertrace/.cache

USER papertrace

CMD ["python", "bot.py"]
