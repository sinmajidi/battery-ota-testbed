FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY edge_gateway.py .
ENV EDGE_ROLE=primary
ENV EDGE_VERSION=1.0.0
CMD ["python", "edge_gateway.py"]
