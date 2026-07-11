FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN pip install --no-cache-dir -e .

RUN useradd --create-home --uid 1000 agent && chown -R agent:agent /app
USER agent

CMD ["configstash-agent", "start"]
