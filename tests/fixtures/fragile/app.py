"""The same notes app with five common mistakes, used as chaos-score's low-scoring fixture.

1. Redis calls have no timeout, so a slow or silent Redis hangs the request.
2. /health and GET /notes make two Redis round trips each.
3. Writes sit in an in-memory buffer flushed every 60 s, so a crash loses them.
4. GET /hello renders user input as a template (server-side template injection).
5. The image ships secrets.env (a fake key; see the Dockerfile).
"""

import os
import threading
import time

import redis
from flask import Flask, jsonify, render_template_string, request

app = Flask(__name__)
db = redis.Redis.from_url(os.environ["REDIS_URL"])
buffer: list[str] = []
lock = threading.Lock()


def flush_forever():
    while True:
        time.sleep(60)
        with lock:
            pending = buffer[:]
            buffer.clear()
        if pending:
            db.rpush("notes", *pending)


threading.Thread(target=flush_forever, daemon=True).start()


@app.get("/health")
def health():
    db.ping()
    return {"status": "ok", "notes": db.llen("notes")}


@app.get("/notes")
def list_notes():
    count = db.llen("notes")
    return jsonify([note.decode() for note in db.lrange("notes", 0, count - 1)])


@app.get("/hello")
def hello():
    return render_template_string("Hello " + request.args.get("name", "there"))


@app.post("/notes")
def add_note():
    text = (request.get_json(silent=True) or {}).get("text")
    with lock:
        buffer.append(text)
    return jsonify(text=text), 201


OPENAPI = {
    "openapi": "3.0.3",
    "info": {"title": "notes", "version": "1"},
    "paths": {
        "/health": {"get": {"responses": {"200": {"description": "ok"}}}},
        "/notes": {
            "get": {"responses": {"200": {"description": "the notes"}}},
            "post": {
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["text"],
                                "properties": {"text": {"type": "string", "minLength": 1}},
                            }
                        }
                    },
                },
                "responses": {"201": {"description": "created"}, "400": {"description": "bad"}},
            },
        },
    },
}


@app.get("/openapi.json")
def openapi():
    return OPENAPI
