FROM python:3.13-slim

# Node.js, npm এবং Chromium (whatsapp-web.js / puppeteer এর জন্য)
RUN apt-get update && apt-get install -y --no-install-recommends \
    nodejs npm chromium fonts-liberation ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# puppeteer নিজে Chrome ডাউনলোড করবে না, সিস্টেমের Chromium ব্যবহার করবে
ENV PUPPETEER_SKIP_DOWNLOAD=true
ENV PUPPETEER_EXECUTABLE_PATH=/usr/bin/chromium

WORKDIR /app
COPY . /app

RUN if [ -f requirements.txt ]; then pip install --no-cache-dir -r requirements.txt; fi
RUN if [ -f package.json ]; then npm install; fi

CMD ["python", "main.py"]
