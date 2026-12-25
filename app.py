
import os, threading, requests
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, jsonify

app = Flask(__name__)
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
OPENROUTER_KEY = os.environ["OPENROUTER_KEY"]
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "troque-isto")
TG = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
OR = "https://openrouter.ai/api/v1"
HEADERS = {"Authorization": f"Bearer {OPENROUTER_KEY}", "Content-Type": "application/json"}

def send(chat_id, text):
    for i in range(0, len(text), 4000):
        requests.post(f"{TG}/sendMessage", json={"chat_id": chat_id, "text": text[i:i+4000]}, timeout=30)

def free_models(n=3):
    try:
        data = requests.get(f"{OR}/models", timeout=20).json()["data"]
        ids = [m["id"] for m in data if m["id"].endswith(":free")]
        # evita modelos muito pequenos/de visao pelo nome
        ids = [i for i in ids if not any(x in i for x in ["-vl", "vision", "embed"])]
        return ids[:n] or ["openrouter/free"]
    except Exception:
        return ["openrouter/free"]

def ask(model, prompt):
    r = requests.post(f"{OR}/chat/completions", headers=HEADERS, timeout=120, json={
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
    })
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]

def process(chat_id, text):
    try:
        send(chat_id, "Consultando 3 IAs e comparando as respostas...")
        models = free_models(3)
        with ThreadPoolExecutor(max_workers=3) as ex:
            answers = list(ex.map(lambda m: _safe(m, text), models))
        answers = [a for a in answers if a]
        if not answers:
            send(chat_id, "As IAs gratuitas nao responderam agora. Tente de novo em alguns minutos.")
            return
        if len(answers) == 1:
            send(chat_id, answers[0]); return
        joined = "\n\n".join(f"RESPOSTA {i+1}:\n{a}" for i, a in enumerate(answers))
        judge_prompt = (
            "Voce e um juiz. Abaixo estao respostas de IAs diferentes para a mesma pergunta. "
            "Entregue UMA resposta final em portugues, corrigindo erros, juntando o que cada uma tem de melhor "
            "e sem mencionar que houve varias respostas.\n\nPERGUNTA:\n" + text + "\n\n" + joined
        )
        try:
            final = ask("openrouter/free", judge_prompt)
        except Exception:
            final = answers[0]
        send(chat_id, final)
    except Exception as e:
        send(chat_id, f"Deu erro: {e}")

def _safe(model, text):
    try:
        return ask(model, text)
    except Exception:
        return None

@app.get("/")
def health():
    return "bot online"

@app.post(f"/webhook/{WEBHOOK_SECRET}")
def webhook():
    data = request.get_json(force=True, silent=True) or {}
    msg = data.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    text = msg.get("text")
    if chat_id and text:
        if text.startswith("/start"):
            send(chat_id, "Oi! Manda sua pergunta que eu consulto 3 IAs e te entrego a melhor resposta combinada.")
        else:
            threading.Thread(target=process, args=(chat_id, text), daemon=True).start()
    return jsonify(ok=True)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
