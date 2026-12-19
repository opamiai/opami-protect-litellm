# LiteLLM with the Opami Protect plugin. The versions are the ones tested in compat/RESULTS.md.
FROM python:3.12-slim
ARG LITELLM_VERSION=1.114.1
# The plugin, from PyPI, by version. See docker-compose.local.yml to use the file from this repository instead.
ARG PLUGIN_SPEC="opami-protect-litellm[redis]==0.2.0"
RUN pip install --no-cache-dir "litellm[proxy]==${LITELLM_VERSION}" ${PLUGIN_SPEC}
WORKDIR /app
COPY config.yaml /app/config.yaml
EXPOSE 4000
CMD ["litellm", "--config", "/app/config.yaml", "--host", "0.0.0.0", "--port", "4000"]
