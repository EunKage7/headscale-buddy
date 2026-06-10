FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py .

# the history db lives in /data — mount a volume there
ENV DB_PATH=/data/buddy.db
VOLUME /data

CMD ["python", "bot.py"]
