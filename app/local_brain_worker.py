"""Resident local brain worker: model loads once, answers in seconds.

Run by the local-brain venv python (llama_cpp lives there), spoken
to over stdin/stdout JSON lines by app.brain. One request per line:
  {"system": ..., "question": ..., "max_tokens": 90}
One reply per line: {"ok": true, "text": ...}

The old route spawned a fresh process per question and reloaded
the model every time (~10s), so general questions timed out.
Resident, the same model answers a short reply in ~1-3s on CPU.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> None:
    from llama_cpp import Llama

    model = os.environ.get(
        "TWINVISIT_LOCAL_BRAIN_MODEL",
        str(Path.home() / "workspace/local-brain/model.gguf"))
    llm = Llama(model_path=model, n_ctx=2048, n_threads=2,
                verbose=False)
    print(json.dumps({"ready": True}), flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            out = llm.create_chat_completion(
                messages=[
                    {"role": "system", "content": req.get("system", "")},
                    {"role": "user", "content": req.get("question", "")},
                ],
                max_tokens=int(req.get("max_tokens") or 90),
                temperature=0.7)
            text = out["choices"][0]["message"]["content"].strip()
            print(json.dumps({"ok": bool(text), "text": text}),
                  flush=True)
        except Exception as exc:  # report type only, keep serving
            print(json.dumps({"ok": False,
                              "error": type(exc).__name__}), flush=True)


if __name__ == "__main__":
    main()
