FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "aiohttp>=3.11,<4"
WORKDIR /app
COPY server.py launcher.py VERSION ./
COPY static static
CMD ["python", "launcher.py"]
