import os, json, base64, threading, urllib.request, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from concurrent.futures import ThreadPoolExecutor

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
KEY = os.environ.get("OPENROUTER_KEY", "")
GROQ = os.environ.get("GROQ_KEY", "")
SECRET = os.environ.get("WEBHOOK_SECRET", "")
TG = f"https://api.telegram.org/bot{TOKEN}"
MODELS = ["meta/muse-ember-1.1:free", "google/gemma-4-31b-it:free", "nvidia/nemotron-3.5-super-vl:free"]
VISION = ["nvidia/nemotron-3.5-super-vl:free", "google/gemma-4-31b-it:free", "google/gemma-4-26b-a4b-it:free", "openrouter/free"]
STT = "fish-audio/transcribe-2-pro:free"
MEM = {}  # chat_id -> [{"role":..., "content":...}]
LOCK = threading.Lock()

def post(url, data, headers=None, timeout=180):
    req = urllib.request.Request(url, data=json.dumps(data).encode(),
        headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def tg(method, data):
    try: return post(f"{TG}/{method}", data, timeout=60)
    except Exception as e: print(method, e)

def send(chat, text):
    for i in range(0, len(text), 4000):
        tg("sendMessage", {"chat_id": chat, "text": text[i:i+4000]})

def send_doc(chat, filename, content_bytes, caption=""):
    boundary = "----botboundary1234"
    body = b""
    for name, val in [("chat_id", str(chat)), ("caption", caption)]:
        body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode()
    body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n".encode()
    body += content_bytes + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"{TG}/sendDocument", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try: urllib.request.urlopen(req, timeout=60).read()
    except Exception as e: print("sendDocument", e)

def download(file_id):
    info = post(f"{TG}/getFile", {"file_id": file_id}, timeout=30)
    path = info["result"]["file_path"]
    with urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=60) as r:
        return r.read(), path

def ask(model, messages, timeout=180):
    try:
        r = post("https://openrouter.ai/api/v1/chat/completions",
                 {"model": model, "messages": messages},
                 {"Authorization": f"Bearer {KEY}"}, timeout=timeout)
        return r["choices"][0]["message"]["content"].strip()
    except urllib.error.HTTPError as e:
        print(model, e.code, e.read().decode()[:300]); return None
    except Exception as e:
        print(model, e); return None


def vision_models():
    try:
        req = urllib.request.Request("https://openrouter.ai/api/v1/models")
        data = json.loads(urllib.request.urlopen(req, timeout=30).read())["data"]
        found = [m["id"] for m in data if m["id"].endswith(":free")
                 and "image" in (m.get("architecture", {}).get("input_modalities") or [])]
        return found + [v for v in VISION if v not in found]
    except Exception as e:
        print("vision_models", e); return VISION

def history(chat):
    with LOCK: return list(MEM.get(chat, []))

def remember(chat, user, assistant):
    with LOCK:
        h = MEM.setdefault(chat, [])
        h += [{"role": "user", "content": user}, {"role": "assistant", "content": assistant}]
        del h[:-20]  # ultimas 10 trocas

def panel(chat, question):
    msgs = [{"role": "system", "content": "Responda em portugues, de forma clara e direta."}] \
           + history(chat) + [{"role": "user", "content": question}]
    with ThreadPoolExecutor(3) as ex:
        answers = [a for a in ex.map(lambda m: ask(m, msgs), MODELS) if a]
    if not answers: return None
    if len(answers) == 1: return answers[0]
    joined = "\n\n".join(f"--- Resposta {i+1} ---\n{a}" for i, a in enumerate(answers))
    judge = [{"role": "system", "content": "Voce recebe respostas de IAs diferentes para a mesma pergunta. Monte UMA resposta final em portugues, aproveitando o melhor de cada uma, corrigindo divergencias e sem mencionar que houve varias respostas."},
             {"role": "user", "content": f"Pergunta: {question}\n\n{joined}"}]
    return ask(MODELS[0], judge) or answers[0]

def make_pdf(text):
    lines = []
    for para in text.split("\n"):
        while len(para) > 95: lines.append(para[:95]); para = para[95:]
        lines.append(para)
    stream = "BT /F1 11 Tf 50 800 Td 14 TL "
    for ln in lines[:52]:
        esc = ln.encode("latin-1", "replace").decode("latin-1").replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream += f"({esc}) Tj T* "
    stream += "ET"
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream.encode("latin-1") + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out)); out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs)+1}\n0000000000 65535 f \n".encode()
    for off in offsets: out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer << /Size {len(objs)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return out

def deliver(chat, question, answer, fmt):
    remember(chat, question, answer)
    if fmt == "pdf":
        send_doc(chat, "resposta.pdf", make_pdf(answer), "Aqui esta em PDF")
    elif fmt == "txt":
        send_doc(chat, "resposta.txt", answer.encode(), "Aqui esta em texto")
    elif fmt == "csv":
        send_doc(chat, "resposta.csv", answer.encode(), "Aqui esta a planilha")
    else:
        send(chat, answer)

def handle(msg):
    chat = msg["chat"]["id"]
    tg("sendChatAction", {"chat_id": chat, "action": "typing"})
    try:
        if "photo" in msg:
            send(chat, "Recebi a foto, deixa eu olhar...")
            data, _ = download(msg["photo"][-1]["file_id"])
            q = msg.get("caption") or "Descreva esta imagem e leia qualquer texto que houver nela."
            b64 = base64.b64encode(data).decode()
            msgs = [{"role": "user", "content": [
                {"type": "text", "text": q + " Responda em portugues."},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}]}]
            ans = None
            for vm in vision_models()[:4]:
                ans = ask(vm, msgs, timeout=45)
                if ans: break
            if ans: deliver(chat, f"[foto] {q}", ans, None)
            else: send(chat, "Nao consegui ler a foto agora. Tenta de novo em um minuto.")
            return
        if "voice" in msg or "audio" in msg:
            f = msg.get("voice") or msg.get("audio")
            data, path = download(f["file_id"])
            fmt = path.rsplit(".", 1)[-1].lower()
            b64a = base64.b64encode(data).decode()
            text = ""
            if GROQ:
                try:
                    boundary = "----groqboundary1234"
                    body = b""
                    for name, val in [("model", "whisper-large-v3-turbo"), ("language", "pt")]:
                        body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode()
                    body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.{fmt}\"\r\nContent-Type: audio/ogg\r\n\r\n".encode()
                    body += data + f"\r\n--{boundary}--\r\n".encode()
                    req = urllib.request.Request("https://api.groq.com/openai/v1/audio/transcriptions",
                        data=body, headers={"Authorization": f"Bearer {GROQ}",
                        "Content-Type": f"multipart/form-data; boundary={boundary}"})
                    text = (json.loads(urllib.request.urlopen(req, timeout=60).read()).get("text") or "").strip()
                except urllib.error.HTTPError as e:
                    print("groq", e.code, e.read().decode()[:300])
                except Exception as e:
                    print("groq", e)
            try:
                if text: raise Exception("ja transcrito")
                r = post("https://openrouter.ai/api/v1/audio/transcriptions",
                         {"model": STT, "input_audio": {"data": b64a, "format": fmt}},
                         {"Authorization": f"Bearer {KEY}"}, timeout=60)
                text = (r.get("text") or "").strip()
            except urllib.error.HTTPError as e:
                print("stt", e.code, e.read().decode()[:300])
            except Exception as e:
                print("stt", e)
            if not text:
                for am in ["nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free", "openrouter/free"]:
                    text = ask(am, [{"role": "user", "content": [
                        {"type": "text", "text": "Transcreva este audio em portugues, palavra por palavra. Responda somente com a transcricao."},
                        {"type": "input_audio", "input_audio": {"data": b64a, "format": fmt}}]}], timeout=60) or ""
                    if text: break
            if not text:
                send(chat, "Nao consegui entender o audio. Tenta gravar de novo, mais perto do microfone."); return
            send(chat, f"🎤 Entendi: {text}")
            ans = panel(chat, text)
            if ans: deliver(chat, text, ans, None)
            else: send(chat, "As IAs nao responderam agora, pode ser o limite do dia. Tenta mais tarde.")
            return
        text = (msg.get("text") or "").strip()
        if not text: return
        if text.startswith("/start"):
            send(chat, "Oi! Manda uma pergunta, uma foto ou um audio.\nEu lembro da conversa (manda /limpar pra esquecer).\nPra receber a resposta em arquivo, comeca a pergunta com /pdf, /txt ou /planilha."); return
        if text.startswith("/limpar"):
            with LOCK: MEM.pop(chat, None)
            send(chat, "Pronto, esqueci a conversa. Pode comecar outra."); return
        fmt = None
        for cmd, f in [("/pdf", "pdf"), ("/txt", "txt"), ("/planilha", "csv")]:
            if text.lower().startswith(cmd):
                fmt, text = f, text[len(cmd):].strip(); break
        low = text.lower()
        if not fmt and ("em pdf" in low or "arquivo pdf" in low): fmt = "pdf"
        if not fmt and ("em txt" in low or "arquivo de texto" in low): fmt = "txt"
        if not text:
            send(chat, "Escreve a pergunta depois do comando, tipo: /pdf o que e fotossintese"); return
        if fmt == "csv":
            text += "\nResponda SOMENTE em formato CSV, com cabecalho, usando ponto e virgula como separador, sem explicacoes."
        ans = panel(chat, text)
        if ans: deliver(chat, text, ans, fmt)
        else: send(chat, "As IAs nao responderam agora, pode ser o limite do dia (zera as 20h). Tenta mais tarde.")
    except Exception as e:
        print("erro", e)
        send(chat, "Deu um erro aqui do meu lado. Tenta de novo em um minuto.")

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != f"/webhook/{SECRET}":
            self.send_response(403); self.end_headers(); return
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
        try:
            update = json.loads(body)
            if "message" in update:
                threading.Thread(target=handle, args=(update["message"],), daemon=True).start()
        except Exception as e: print(e)
    def log_message(self, *a): pass


def app(environ, start_response):
    path = environ.get("PATH_INFO", "/")
    if environ.get("REQUEST_METHOD") == "POST":
        if path != f"/webhook/{SECRET}":
            start_response("403 Forbidden", [("Content-Type", "text/plain")]); return [b"forbidden"]
        body = environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0))
        try:
            update = json.loads(body)
            if "message" in update:
                threading.Thread(target=handle, args=(update["message"],), daemon=True).start()
        except Exception as e: print(e)
    start_response("200 OK", [("Content-Type", "text/plain")]); return [b"ok"]

if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), H).serve_forever()
