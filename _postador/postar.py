# -*- coding: utf-8 -*-
"""
POSTADOR DO INSTAGRAM NO GITHUB (@rebootnerd) - (04/12)

Roda no GitHub Actions a cada ~10 min, com o PC desligado. NÃO cria nada: o monitor (no PC) prepara tudo e deixa
na fila (_postador/fila.json, criptografada). Aqui só se publica na hora marcada:
  - Reel: usa o container que o monitor já preparou na Meta; se venceu (24 h), prepara de novo pelo link do vídeo
    que o monitor deixou na fila (uns 30 min antes da hora).
  - Story: prepara a imagem pelo link e publica na hora.
Avisa no Telegram e grava o resultado na fila (o monitor lê quando o PC ligar e faz o resto: ' ok' no txt, etc.).

Este arquivo é instalado pelo Instalar_Postador_GitHub.bat (cópia em Automacoes\\postador_github). Não tem senha
aqui: tokens ficam nos Secrets do repositório.
"""
import base64
import html
import json
import os
import sys
import time

import requests
from nacl.secret import SecretBox

REPO = os.environ["GITHUB_REPOSITORY"]
GH_TOKEN = os.environ["GITHUB_TOKEN"]
CAMINHO_FILA = "_postador/fila.json"
IG_TOKEN = os.environ.get("IG_TOKEN", "")
IG_USER = os.environ.get("IG_USER_ID", "")
GRAPH = os.environ.get("GRAPH_VERSION") or "v25.0"
TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")
BOX = SecretBox(base64.b64decode(os.environ["FILA_CHAVE"]))

JANELA_PUBLICAR = 12 * 60      # publica o que vence até 12 min à frente (espera o minuto exato)
JANELA_PREPARAR = 40 * 60      # Reel sem container válido: prepara pelo link até 40 min antes
MAX_ATRASO = 6 * 3600          # passou 6 h da hora e ninguém postou: desiste e avisa
MAX_TENTATIVAS = 3
GUARDAR_DIAS = 7
BASE = f"https://graph.facebook.com/{GRAPH}"
CAB_GH = {"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json"}
URL_FILA = f"https://api.github.com/repos/{REPO}/contents/{CAMINHO_FILA}"


# ------------------------------------------------------------------ fila no repositório
def ler_fila():
    r = requests.get(URL_FILA, headers=CAB_GH, timeout=30)
    if r.status_code == 404:
        return {"itens": {}}, None
    r.raise_for_status()
    j = r.json()
    return json.loads(base64.b64decode(j["content"]).decode("utf-8") or "{}") or {"itens": {}}, j["sha"]


def mudar_item(chave, mudancas):
    """Grava só este item (lê de novo e tenta outra vez se o PC mexeu na fila ao mesmo tempo)."""
    for _ in range(6):
        fila, sha = ler_fila()
        it = fila.setdefault("itens", {}).get(chave)
        if it is None:
            return None
        it.update(mudancas, atualizado=int(time.time()))
        corpo = {"message": f"postador: {chave} {mudancas.get('estado', '')}".strip(),
                 "content": base64.b64encode(json.dumps(fila, ensure_ascii=False, indent=1).encode()).decode()}
        if sha:
            corpo["sha"] = sha
        r = requests.put(URL_FILA, headers=CAB_GH, json=corpo, timeout=60)
        if r.status_code in (200, 201):
            return it
        time.sleep(3)
    print(f"[!] Não consegui gravar a fila ({chave}).")
    return None


def abrir(it):
    return json.loads(BOX.decrypt(base64.b64decode(it["dados"])).decode("utf-8"))


# ------------------------------------------------------------------ Telegram
def telegram(texto):
    if not (TG_TOKEN and TG_CHAT):
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                      data={"chat_id": TG_CHAT, "text": texto[:4000], "parse_mode": "HTML",
                            "disable_web_page_preview": "true"}, timeout=30)
    except Exception as e:
        print(f"[!] Telegram: {e}")


# ------------------------------------------------------------------ Meta
def status_container(cid):
    try:
        j = requests.get(f"{BASE}/{cid}", params={"fields": "status_code,status", "access_token": IG_TOKEN},
                         timeout=30).json()
    except Exception:
        return "", ""
    if "error" in j:
        return "", j["error"].get("message", "")
    return j.get("status_code", ""), j.get("status", "")


def esperar(cid, limite=20 * 60):
    fim = time.time() + limite
    st = ""
    while time.time() < fim:
        st, det = status_container(cid)
        if st in ("FINISHED", "PUBLISHED"):
            return st
        if st in ("ERROR", "EXPIRED"):
            raise Exception(f"a Meta recusou ({st}): {det}")
        time.sleep(10)
    raise Exception(f"a Meta não terminou de processar a tempo (último status: {st or 'sem resposta'})")


def criar_container(d, tipo):
    if tipo == "story":
        dados = {"media_type": "STORIES", "image_url": d["image_url"]}
    else:
        dados = {"media_type": "REELS", "video_url": d["video_url"], "caption": d.get("legenda", "")}
        if d.get("cover_url"):
            dados["cover_url"] = d["cover_url"]
    dados["access_token"] = IG_TOKEN
    j = requests.post(f"{BASE}/{IG_USER}/media", data=dados, timeout=120).json()
    if "id" not in j:
        raise Exception(j.get("error", {}).get("message", f"resposta inesperada: {j}"))
    return j["id"]


def container_pronto(chave, it, d, tipo):
    """Devolve um container FINISHED (ou PUBLISHED) para este item; prepara um se precisar."""
    for cid in (d.get("container"), it.get("container")):
        if cid:
            st, _ = status_container(cid)
            if st in ("FINISHED", "PUBLISHED"):
                return cid, st
            if st == "IN_PROGRESS":
                return cid, esperar(cid)
    if tipo == "reel" and not d.get("video_url"):
        raise Exception("o preparo do monitor venceu e não há link do vídeo na fila")
    cid = criar_container(d, tipo)
    mudar_item(chave, {"container": cid})
    return cid, esperar(cid)


def publicar(cid):
    j = requests.post(f"{BASE}/{IG_USER}/media_publish", data={"creation_id": cid, "access_token": IG_TOKEN},
                      timeout=120).json()
    if "id" not in j:
        raise Exception(j.get("error", {}).get("message", f"resposta inesperada: {j}"))
    return j["id"]


def link_da_midia(mid):
    try:
        return requests.get(f"{BASE}/{mid}", params={"fields": "permalink", "access_token": IG_TOKEN},
                            timeout=30).json().get("permalink", "")
    except Exception:
        return ""


# ------------------------------------------------------------------ um item
def processar(chave, it, agora):
    tipo = it.get("tipo", "reel")
    d = abrir(it)
    rot = html.escape(d.get("rotulo") or chave)
    ts = int(it["ts"])
    if agora > ts + MAX_ATRASO:
        mudar_item(chave, {"estado": "erro", "detalhe": "passou 6 h da hora e não foi publicado"})
        telegram(f"⚠️ Instagram NÃO saiu · <b>{rot}</b>: passou 6 h da hora marcada. Ligue o PC ou poste à mão.")
        return
    if tipo == "reel" and ts - agora > JANELA_PUBLICAR:
        container_pronto(chave, it, d, tipo)          # só deixa pronto; publica numa próxima volta
        return
    cid, st = container_pronto(chave, it, d, tipo)
    espera = ts - time.time()
    if espera > 0:
        print(f"[i] {chave}: esperando {int(espera)} s até a hora marcada...")
        time.sleep(espera)
    fila, _ = ler_fila()                               # o PC pode ter cancelado (ou postado) enquanto eu esperava
    atual = fila.get("itens", {}).get(chave) or {}
    if atual.get("estado") != "aguardando":
        print(f"[i] {chave}: está '{atual.get('estado')}' na fila; não publico.")
        return
    if st == "PUBLISHED" or status_container(cid)[0] == "PUBLISHED":
        mudar_item(chave, {"estado": "postado", "detalhe": "a Meta diz que já foi publicado"})
        return
    mid = publicar(cid)
    link = link_da_midia(mid)
    mudar_item(chave, {"estado": "postado", "media_id": mid, "link": link, "postado_em": int(time.time())})
    atraso = int((time.time() - ts) // 60)
    extra = f" (atrasado {atraso} min)" if atraso >= 15 else ""
    if tipo == "story":
        telegram(f"⭐ <b>Story de review postado</b> · {rot} <i>(pelo GitHub)</i>{extra}")
    else:
        telegram(f"✅ 📸 Instagram postado · <b>{rot}</b> <i>(pelo GitHub)</i>{extra}" + (f"\n{link}" if link else ""))
    print(f"[+] {chave}: publicado ({mid}).")


def limpar_antigos(fila, agora):
    velhos = [k for k, it in fila.get("itens", {}).items()
              if it.get("estado") != "aguardando" and agora - int(it.get("atualizado") or it.get("ts") or 0)
              > GUARDAR_DIAS * 86400]
    if not velhos:
        return
    for _ in range(4):
        fila, sha = ler_fila()
        for k in velhos:
            fila.get("itens", {}).pop(k, None)
        corpo = {"message": "postador: limpeza", "sha": sha,
                 "content": base64.b64encode(json.dumps(fila, ensure_ascii=False, indent=1).encode()).decode()}
        if requests.put(URL_FILA, headers=CAB_GH, json=corpo, timeout=60).status_code in (200, 201):
            return
        time.sleep(3)


def main():
    if not (IG_TOKEN and IG_USER):
        print("[!] Faltam os Secrets IG_TOKEN / IG_USER_ID. Rode o Instalar_Postador_GitHub.bat no PC.")
        return 1
    agora = time.time()
    fila, _ = ler_fila()
    itens = sorted(((int(it.get("ts") or 0), k, it) for k, it in fila.get("itens", {}).items()
                    if it.get("estado") == "aguardando"), key=lambda x: x[0])
    for ts, chave, it in itens:
        janela = JANELA_PREPARAR if it.get("tipo", "reel") == "reel" else JANELA_PUBLICAR
        if ts - time.time() > janela:
            continue
        try:
            processar(chave, it, time.time())
        except Exception as e:
            n = int(it.get("tentativas") or 0) + 1
            msg = str(e)[:300]
            print(f"[!] {chave}: {msg}")
            if n >= MAX_TENTATIVAS:
                mudar_item(chave, {"estado": "erro", "tentativas": n, "detalhe": msg})
                try:
                    rot = html.escape(abrir(it).get("rotulo") or chave)
                except Exception:
                    rot = chave
                telegram(f"⚠️ Instagram NÃO saiu · <b>{rot}</b> (GitHub, {n} tentativas):\n<code>{html.escape(msg)}</code>\n"
                         "Se o PC estiver ligado, o monitor tenta sozinho.")
            else:
                mudar_item(chave, {"tentativas": n, "detalhe": msg})
    limpar_antigos(fila, agora)
    return 0


if __name__ == "__main__":
    sys.exit(main())
