FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY serve.py index.html ./
ENV HOST=0.0.0.0 PORT=8000 PYTHONUNBUFFERED=1
USER nobody
EXPOSE 8000
CMD ["python", "serve.py"]
