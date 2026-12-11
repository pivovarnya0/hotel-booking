FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
EXPOSE 5001
# 1 процесс + потоки: идемпотентность хранится в памяти процесса
CMD ["gunicorn", "-b", "0.0.0.0:5001", "-w", "1", "--threads", "16", "--timeout", "30", "app:app"]
