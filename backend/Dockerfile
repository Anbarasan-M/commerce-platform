# 1. Base Python image
FROM python:3.14-slim

# 2. Set working directory inside the container
WORKDIR /app

# 3. Prevent Python from creating bytecode files
ENV PYTHONDONTWRITEBYTECODE=1

# 4. Show logs immediately
ENV PYTHONUNBUFFERED=1

# 5. Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# 6. Copy dependency list
COPY requirements.txt .

# 7. Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# 8. Copy application code
COPY . .

# 9. Expose FastAPI port
EXPOSE 8000

# 10. Default startup command
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]