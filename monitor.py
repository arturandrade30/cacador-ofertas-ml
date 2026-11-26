import json
import os
import re
import statistics
import time
from pathlib import Path
from urllib.parse import quote_plus

import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
ALVOS_PATH = BASE_DIR / "alvos.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
}


def carregar_alvos() -> list[dict]:
    if not ALVOS_PATH.exists():
        return []
    with ALVOS_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def enviar_telegram(mensagem: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not token or not chat_id:
        print("[AVISO] Variaveis TELEGRAM_BOT_TOKEN ou TELEGRAM_CHAT_ID ausentes.")
        print(mensagem)
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": mensagem,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    resp = requests.post(url, json=payload, timeout=20)
    if resp.status_code != 200:
        print(f"[ERRO TELEGRAM] HTTP {resp.status_code}: {resp.text}")
        return False
    return True


def contem_palavra_bloqueada(titulo: str, palavras: list[str]) -> bool:
    titulo_norm = titulo.lower()
    for palavra in palavras:
        p = palavra.strip().lower()
        if p and re.search(rf"\b{re.escape(p)}\b", titulo_norm):
            return True
    return False


def coletar_anuncios(alvo: dict) -> list[dict]:
    termo = quote_plus(alvo["termo"])
    url = f"https://lista.mercadolivre.com.br/{termo}"
    limite = int(alvo.get("limite_amostra", 40))
    bloqueadas = alvo.get("bloquear_palavras", [])

    resp = requests.get(url, headers=HEADERS, timeout=20)
    if resp.status_code != 200:
        print(f"[AVISO] {alvo['termo']}: HTTP {resp.status_code}")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    itens = soup.select("li.ui-search-layout__item, div.ui-search-result__wrapper")

    anuncios = []
    for item in itens:
        titulo_el = item.select_one(
            "a.poly-component__title, h2.ui-search-item__title, a.ui-search-link__title-card"
        )
        preco_el = item.select_one(
            "div.poly-price__current span.andes-money-amount__fraction, "
            "span.andes-money-amount__fraction"
        )
        centavos_el = item.select_one(
            "div.poly-price__current span.andes-money-amount__cents, "
            "span.andes-money-amount__cents"
        )

        if not titulo_el or not preco_el:
            continue

        titulo = titulo_el.get_text(" ", strip=True)
        if contem_palavra_bloqueada(titulo, bloqueadas):
            continue

        link = titulo_el.get("href", url)
        reais_str = re.sub(r"[^\d]", "", preco_el.get_text(strip=True))
        centavos_str = (
            re.sub(r"[^\d]", "", centavos_el.get_text(strip=True))
            if centavos_el
            else "00"
        )
        centavos_str = (centavos_str + "00")[:2]

        if not reais_str:
            continue

        try:
            preco = float(f"{reais_str}.{centavos_str}")
        except ValueError:
            continue

        if preco > 0:
            anuncios.append({"titulo": titulo, "preco": preco, "link": link})

        if len(anuncios) >= limite:
            break

    return anuncios


def calcular_referencia_e_oportunidades(alvo: dict, anuncios: list[dict]):
    precos = [a["preco"] for a in anuncios]
    if len(precos) < 6:
        return None, None, []

    mediana = statistics.median(precos)
    piso_prop = float(alvo.get("piso_proporcao_mediana", 0.45))
    preco_piso = mediana * piso_prop

    base_valida = [
        a for a in anuncios if preco_piso <= a["preco"] <= (mediana * 3.50)
    ]
    if len(base_valida) < 5:
        base_valida = anuncios

    ref = statistics.median(a["preco"] for a in base_valida)
    desconto_min = float(alvo.get("desconto_minimo_pct", 25))
    teto_oferta = ref * (1.0 - (desconto_min / 100.0))

    oportunidades = []
    for item in base_valida:
        if item["preco"] <= teto_oferta:
            desconto_real = ((ref - item["preco"]) / ref) * 100.0
            oportunidades.append(
                {
                    "titulo": item["titulo"],
                    "preco": item["preco"],
                    "desconto_pct": desconto_real,
                    "link": item["link"],
                }
            )

    oportunidades.sort(key=lambda x: x["preco"])
    return ref, teto_oferta, oportunidades


def executar():
    alvos = carregar_alvos()
    if not alvos:
        print("[INFO] Nenhum alvo em alvos.json.")
        return

    for alvo in alvos:
        desconto_min = float(alvo.get("desconto_minimo_pct", 25))
        anuncios = coletar_anuncios(alvo)
        ref, teto_oferta, oportunidades = calcular_referencia_e_oportunidades(alvo, anuncios)

        if ref is None:
            print(f"[SEM BASE] {alvo['termo']}: poucos itens validos coletados.")
            continue

        if not oportunidades:
            print(
                f"[NORMAL] {alvo['termo']} | Mediana: R$ {ref:.2f} | "
                f"Corte ({desconto_min:.0f}%): R$ {teto_oferta:.2f}"
            )
        else:
            linhas = [
                f"<b>Achados abaixo da mediana: {alvo['termo']}</b>",
                f"Mediana: R$ {ref:.2f} | Corte: R$ {teto_oferta:.2f} (-{desconto_min:.0f}%)",
                "",
            ]
            for idx, op in enumerate(oportunidades[:5], start=1):
                linhas.append(
                    f"{idx}. <b>R$ {op['preco']:.2f}</b> (-{op['desconto_pct']:.0f}%) - {op['titulo']}\n"
                    f"   <a href=\"{op['link']}\">Ver anuncio</a>"
                )

            if enviar_telegram("\n".join(linhas)):
                print(
                    f"[ALERTA ENVIADO] {alvo['termo']}: {len(oportunidades)} item(ns) abaixo de R$ {teto_oferta:.2f}"
                )

        time.sleep(3)


if __name__ == "__main__":
    executar()
