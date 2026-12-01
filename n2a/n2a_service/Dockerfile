FROM python:3.12-slim
WORKDIR /app
COPY n2a_service/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY n2a_service /app/n2a_service
COPY n2a_protocol /app/n2a_protocol
COPY n2a_orchestrator /app/n2a_orchestrator
COPY task_packages /app/task_packages
RUN useradd --create-home --uid 10001 n2a && mkdir -p /data/runs && chown -R n2a:n2a /data
USER n2a
EXPOSE 8080
CMD ["python", "-m", "n2a_service", "--host", "0.0.0.0", "--port", "8080", "--runs", "/data/runs"]
