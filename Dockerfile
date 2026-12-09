FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1
COPY server.py pending.py record.py permits.py rebuild.py ./
COPY public ./public
ENV HOST=0.0.0.0
CMD ["python", "server.py"]
