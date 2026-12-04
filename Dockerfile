FROM python:3.12-slim
WORKDIR /app
COPY . .
EXPOSE 8901
CMD ["python", "-m", "mock_erp.server", "8901", "/data/erp.db"]
