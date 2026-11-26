import json
import os
import re
import statistics
import time
from pathlib import Path
from urllib.parse import quote_plus

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
ALVOS_PATH = BASE_DIR / "alvos.json"


def carregar_alvos() -> list[dict]:
    if not ALVOS_PATH.exists():
        return []
    with ALVOS_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def enviar_telegram(mensagem: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not token or not chat_id or not chat_id.lstrip("-").isdigit():
        print(f"[ERRO CONFIG] TELEGRAM_BOT_TOKEN ou TELEGRAM_CHAT_ID invalido: '{chat_id}'")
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


def extrair_do_html(html: str, url_fallback: str, limite: int, bloqueadas: list[str]) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    anuncios = []

    # 1. Tenta extrair via JSON-LD estruturado (mais estavel contra mudanca de CSS)
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            dados = json.loads(script.string or "")
        except Exception:
            continue
        itens_ld = dados if isinstance(dados, list) else dados.get("itemListElement", [])
        for entry in itens_ld:
            prod = entry.get("item", entry) if isinstance(entry, dict) else {}
            if not isinstance(prod, dict):
                continue
            titulo = str(prod.get("name", "")).strip()
            offers = prod.get("offers", {})
            if isinstance(offers, list):
                offers = offers[0] if offers else {}
            preco = offers.get("price") if isinstance(offers, dict) else None
            link = prod.get("url") or (offers.get("url") if isinstance(offers, dict) else None) or url_fallback

            if not titulo or preco is None or contem_palavra_bloqueada(titulo, bloqueadas):
                continue
            try:
                preco_float = float(preco)
            except (ValueError, TypeError):
                continue
            if preco_float > 0:
                anuncios.append({"titulo": titulo, "preco": preco_float, "link": link})
            if len(anuncios) >= limite:
                return anuncios

    if len(anuncios) >= 6:
        return anuncios

    # 2. Fallback pelos cards visuais renderizados
    itens = soup.select("li.ui-search-layout__item, div.ui-search-result__wrapper, div.poly-card")
    for item in itens:
        titulo_el = item.select_one(
            "a.poly-component__title, h2.ui-search-item__title, a.ui-search-link__title-card, h3 a"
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

        link = titulo_el.get("href", url_fallback)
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

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale="pt-BR",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/126.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        for alvo in alvos:
            termo = quote_plus(alvo["termo"])
            url = f"https://lista.mercadolivre.com.br/{termo}"
            limite = int(alvo.get("limite_amostra", 40))
            bloqueadas = alvo.get("bloquear_palavras", [])
            desconto_min = float(alvo.get("desconto_minimo_pct", 25))

            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)
                html = page.content()
            except Exception as e:
                print(f"[ERRO PAGINA] {alvo['termo']}: {e}")
                continue

            anuncios = extrair_do_html(html, url, limite, bloqueadas)
            ref, teto_oferta, oportunidades = calcular_referencia_e_oportunidades(alvo, anuncios)

            if ref is None:
                titulo_pag = page.title()
                print(
                    f"[SEM BASE] {alvo['termo']}: {len(anuncios)} itens | Titulo pagina: {titulo_pag}"
                )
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

        browser.close()


if __name__ == "__main__":
    executar()
