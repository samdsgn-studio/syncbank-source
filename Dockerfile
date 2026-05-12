FROM docker:27-cli AS docker-cli
RUN set -eux; \
    plugin=""; \
    for p in \
      /usr/local/lib/docker/cli-plugins/docker-compose \
      /usr/libexec/docker/cli-plugins/docker-compose \
      /usr/local/libexec/docker/cli-plugins/docker-compose; do \
      if [ -x "$p" ]; then \
        plugin="$p"; \
        break; \
      fi; \
    done; \
    test -n "$plugin"; \
    mkdir -p /out; \
    cp "$plugin" /out/docker-compose

FROM python:3.12-slim
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker-cli /out/docker-compose /usr/local/lib/docker/cli-plugins/docker-compose
COPY --from=docker-cli /out/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential libffi-dev curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /workspace

COPY app/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

EXPOSE 3030

CMD ["python", "app/setup_wizard.py", "--host", "0.0.0.0", "--port", "3030", "--no-browser"]
