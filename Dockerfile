# Official Playwright image: Chromium + all system deps preinstalled.
# Keep this tag in sync with the playwright version in requirements.txt.
FROM mcr.microsoft.com/playwright/python:v1.55.0-noble

WORKDIR /app

# Install Python deps first for better layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Base image already ships browsers; safety net if versions drift
RUN python -m playwright install chromium

COPY . .

# PaaS platforms inject $PORT; main.py reads PORT from env via config.py
ENV PORT=8000
EXPOSE 8000

CMD ["python", "main.py"]
