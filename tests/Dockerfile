# Your black-box tests (handout §7.2). Run: docker build -t mytests tests/ && docker run --rm -e BASE_URL=... -e SEED=... -e ADMIN_TOKEN=... mytests
FROM python:3.12-slim
COPY run.py /run.py
CMD ["python", "/run.py"]
