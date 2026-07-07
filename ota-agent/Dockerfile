FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ota_agent.py .
CMD ["python", "ota_agent.py"]
