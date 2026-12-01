FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir boto3==1.43.53 \
    && useradd --create-home --uid 10001 agent
COPY app/__init__.py app/contracts.py app/proof.py app/runtime.py app/history.py ./app/
USER agent
EXPOSE 8080
CMD ["python", "-m", "app.runtime"]
