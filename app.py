import os, json, base64, threading, urllib.request, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from concurrent.futures import ThreadPoolExecutor

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
KEY = os.environ.get("OPENROUTER_KEY", "")
GROQ = next((v.strip() for k,v in os.environ.items() if k.strip().upper().startswith("GROQ") and v.strip()), "")
print("groq configurado:", bool(GROQ), flush=True)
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
    except urllib.error.HTTPError as e:
        print(method, e.code, e.read().decode()[:300], flush=True)
    except Exception as e: print(method, e, flush=True)

def send(chat, text):
    text = (text or "").encode("utf-8", "ignore").decode("utf-8").strip() or "Sem resposta."
    for i in range(0, len(text), 3500):
        chunk = text[i:i+3500]
        if not tg("sendMessage", {"chat_id": chat, "text": chunk}):
            for j in range(0, len(chunk), 1000):
                tg("sendMessage", {"chat_id": chat, "text": chunk[j:j+1000]})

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

def free_models():
    try:
        req = urllib.request.Request("https://openrouter.ai/api/v1/models", headers={"User-Agent": "Mozilla/5.0"})
        data = json.loads(urllib.request.urlopen(req, timeout=30).read())["data"]
        found = [m["id"] for m in data if m["id"].endswith(":free")
                 and "text" in (m.get("architecture", {}).get("input_modalities") or ["text"])]
        pref=[m for m in MODELS if m in found]
        return pref + [m for m in found if m not in pref]
    except Exception as e:
        print("free_models", e); return MODELS

def panel(chat, question):
    msgs = [{"role": "system", "content": "Responda em portugues, de forma clara e direta."}] \
           + history(chat) + [{"role": "user", "content": question}]
    answers, used = [], []
    candidates = free_models()
    for i in range(0, min(len(candidates), 12), 3):
        batch = candidates[i:i+3]
        with ThreadPoolExecutor(3) as ex:
            got = list(ex.map(lambda m: ask(m, msgs, timeout=90), batch))
        for m, a in zip(batch, got):
            if a and len(answers) < 3:
                answers.append(a); used.append(m)
        print("panel", used, flush=True)
        if len(answers) >= 3: break
    if not answers: return None
    if len(answers) == 1: return answers[0]
    joined = "\n\n".join(f"--- Resposta {i+1} ---\n{a}" for i, a in enumerate(answers))
    judge = [{"role": "system", "content": "Voce recebe respostas de IAs diferentes para a mesma pergunta. Monte UMA resposta final em portugues, aproveitando o melhor de cada uma, corrigindo divergencias e sem mencionar que houve varias respostas."},
             {"role": "user", "content": f"Pergunta: {question}\n\n{joined}"}]
    for m in used + candidates:
        r = ask(m, judge, timeout=90)
        if r: return r
    return answers[0]


def make_pdf(text):
    import textwrap
    lines = []
    for para in text.split("\n"):
        lines += textwrap.wrap(para, 92) or [""]
    pages = [lines[i:i+52] for i in range(0, len(lines), 52)] or [[]]
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    kids = b" ".join(f"{3+i*2} 0 R".encode() for i in range(len(pages)))
    objs.append(b"<< /Type /Pages /Kids [" + kids + b"] /Count " + str(len(pages)).encode() + b" >>")
    font_id = 3 + len(pages) * 2
    for pg in pages:
        stream = "BT /F1 11 Tf 50 800 Td 14 TL "
        for ln in pg:
            esc = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream += f"({esc}) Tj T* "
        stream += "ET"
        sb = stream.encode("cp1252", "replace")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {len(objs)+2} 0 R /Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode())
        objs.append(b"<< /Length " + str(len(sb)).encode() + b" >>\nstream\n" + sb + b"\nendstream")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs)+1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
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
            if fmt not in ("flac","mp3","mp4","mpeg","mpga","m4a","ogg","opus","wav","webm"): fmt = "ogg"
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
                        data=body, headers={"Authorization": f"Bearer {GROQ}", "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36", "Accept": "application/json",
                        "Content-Type": f"multipart/form-data; boundary={boundary}"})
                    text = (json.loads(urllib.request.urlopen(req, timeout=60).read()).get("text") or "").strip()
                except urllib.error.HTTPError as e:
                    print("groq", e.code, e.read().decode()[:300])
                except Exception as e:
                    print("groq", e)
            print("groq texto:", bool(text), flush=True)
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
