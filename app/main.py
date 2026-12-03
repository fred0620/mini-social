# Starter stub: only /health. Implement the API specification (openapi.yaml) here or in any language you like.
from fastapi import FastAPI
app = FastAPI()

@app.get("/health")
def health():
    return {"status": "ok"}
