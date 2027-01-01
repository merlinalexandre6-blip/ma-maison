FROM python:3.13-slim
RUN pip install --no-cache-dir "aiohttp>=3.11,<4"
WORKDIR /app
COPY server.py launcher.py VERSION ./
COPY static static
CMD ["python", "launcher.py"]
