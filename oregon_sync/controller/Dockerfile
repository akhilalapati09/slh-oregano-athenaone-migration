# Oregon sync controller image. Build from the repo root (the build context):
#   docker build -f oregon_sync/controller/Dockerfile -t <ecr-repo>:<tag> .
# Only oregon_sync/__init__.py, oregon_sync/common/ and oregon_sync/controller/ go in (tests are kept out by .dockerignore).
# The task definition (aws/sync-stack.yaml) runs it as 10001:10001 with a read-only root filesystem and a volume on /tmp.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

WORKDIR /app
COPY oregon_sync/controller/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY oregon_sync/__init__.py /app/oregon_sync/__init__.py
COPY oregon_sync/common/ /app/oregon_sync/common/
COPY oregon_sync/controller/ /app/oregon_sync/controller/

RUN groupadd --gid 10001 sync \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin sync \
    && mkdir -p /tmp \
    && chown 10001:10001 /tmp \
    && chmod 0700 /tmp
# Declared AFTER the chown: Fargate seeds the task's /tmp volume with this owner and mode (without it the bind mount is
# root-owned 0755 and user 10001 cannot create a temp file).
VOLUME ["/tmp"]

USER 10001:10001
ENTRYPOINT ["python", "-m", "oregon_sync.controller.main"]
CMD ["run"]
