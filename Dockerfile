FROM python:3.12-slim

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    GEMINI_AUTO_REFRESH=false \
    GEMINI_BROWSER_AUTO_LOAD=false \
    GEMINI_TASK_AUTO_APPROVE=false \
    GEMINI_TASK_WEB_APPROVALS=false

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md LICENSE MANIFEST.in ./
COPY src ./src

RUN python -m pip install --upgrade pip \
    && python -m pip install \
      "gemini-auto-approver @ git+https://github.com/Luckycat133/gemini-auto-approver.git@main" \
      "gemini-web-core @ git+https://github.com/Luckycat133/gemini-web-core.git@main" \
      .

ENTRYPOINT ["gemini-web-mcp"]
