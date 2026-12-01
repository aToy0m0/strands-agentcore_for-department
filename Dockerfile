FROM --platform=$BUILDPLATFORM python:3.12-slim AS sdk
RUN pip install --no-cache-dir --no-compile --only-binary=:all: \
    --platform manylinux2014_aarch64 --implementation cp --python-version 3.12 --abi cp312 \
    --target /sdk boto3==1.43.53

FROM python:3.12-slim
WORKDIR /app
COPY --from=sdk /sdk /opt/sdk
COPY app/__init__.py app/contracts.py app/proof.py app/runtime.py app/history.py ./app/
ENV PYTHONPATH=/opt/sdk HOME=/tmp PYTHONDONTWRITEBYTECODE=1
USER 65534:65534
EXPOSE 8080
CMD ["python", "-m", "app.runtime"]
