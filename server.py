import re
import sys
import json
import itertools
import argparse
import asyncio
from datetime import datetime

import aiohttp

try:
    from playwright.async_api import async_playwright, Page, Browser
    PLAYWRIGHT_OK = True
except ImportError:
    PLAYWRIGHT_OK = False


PORTAL_BASE   = "https://portaldatransparencia.gov.br"
SEARCH_URL    = "https://busca.portaldatransparencia.gov.br/busca/pessoa-fisica"
STATIC_TOKEN  = "wtwLC1ItJOLhvc2n6rhY"

_API_HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8",
    "Referer": f"{PORTAL_BASE}/pessoa-fisica/busca/lista",
    "Origin": PORTAL_BASE,
    "X-Requested-With": "XMLHttpRequest",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
}

_BLOCK_TYPES = {"image", "media", "font"}

_STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => false, configurable: true});
Object.defineProperty(navigator, 'plugins', {get: () => [
    {name:'Chrome PDF Plugin', filename:'internal-pdf-viewer', description:'Portable Document Format'},
    {name:'Chrome PDF Viewer', filename:'mhjfbmdgcfjbbpaeojofohoefgiehjai', description:''},
    {name:'Native Client', filename:'internal-nacl-plugin', description:''}
]});
Object.defineProperty(navigator, 'languages', {get: () => ['pt-BR','pt','en-US','en']});
Object.defineProperty(navigator, 'platform', {get: () => 'Win32'});
window.chrome = {runtime: {}, app: {isInstalled: false}};
"""

_debug_saved = asyncio.Event()

# ── Customização de Cores para o Terminal ─────────────────────────────────────
ANSI_RESET  = "\033[0m"
ANSI_BOLD   = "\033[1m"
ANSI_CYAN   = "\033[36m"
ANSI_GREEN  = "\033[32m"
ANSI_RED    = "\033[31m"
ANSI_YELLOW = "\033[33m"
ANSI_GRAY   = "\033[90m"

def exibir_cabecalho():
    print(f"\n{ANSI_CYAN}{ANSI_BOLD} ══════════════════════════════════════════════════════════")
    print(f"  ⚡ zCPF FINDER — CENTRAL TERMINAL INTERATIVA ⚡")
    print(f" ══════════════════════════════════════════════════════════{ANSI_RESET}\n")

def exibir_erro(msg: str):
    print(f"{ANSI_RED}{ANSI_BOLD}[ERRO]{ANSI_RESET} {msg}")

def exibir_sucesso(msg: str):
    print(f"{ANSI_GREEN}{ANSI_BOLD}[SUCESSO]{ANSI_RESET} {msg}")


# ── CPF helpers ───────────────────────────────────────────────────────────────

def _calc_digit(partial: str, weight: int) -> int:
    soma = sum(int(d) * w for d, w in zip(partial, range(weight, 1, -1)))
    resto = (soma * 10) % 11
    return 0 if resto >= 10 else resto


def _build_cpf(base9: str) -> str | None:
    if len(set(base9)) == 1:
        return None
    d1 = _calc_digit(base9, 10)
    d2 = _calc_digit(base9 + str(d1), 11)
    return base9 + str(d1) + str(d2)


def fmt(cpf: str) -> str:
    return f"{cpf[:3]}.{cpf[3:6]}.{cpf[6:9]}-{cpf[9:]}"


def generate_candidates(mask: str) -> list[str] | None:
    clean = re.sub(r"[^0-9Xx]", "", mask).upper()
    if len(clean) != 11:
        exibir_erro(f"Máscara inválida: '{mask}'. Utilize o formato padrão (Ex: XXX.452.217-XX)")
        return None

    prefix = list(clean[:9])
    x_pos = [i for i, c in enumerate(prefix) if c == "X"]

    out = []
    for combo in itertools.product(range(10), repeat=len(x_pos)):
        if x_pos and x_pos[0] == 0 and all(x_pos[k] == k for k in range(len(x_pos))) and combo == (0,) * len(x_pos):
            continue
        base = prefix.copy()
        for pos, digit in zip(x_pos, combo):
            base[pos] = str(digit)
        cpf = _build_cpf("".join(base))
        if cpf:
            out.append(cpf)
    return out


# ── Opção 1: Calcular Dígitos Verificadores ───────────────────────────────────

def cmd_calcular(nove_digitos: str) -> None:
    limpo = re.sub(r"\D", "", nove_digitos)

    if len(limpo) != 9:
        exibir_erro(f"Informe exatamente 9 dígitos numéricos. Recebido: '{nove_digitos}'")
        return

    cpf = _build_cpf(limpo)

    if cpf is None:
        exibir_erro(f"Sequência inválida — CPFs com todos os dígitos iguais são rejeitados.")
        return

    print(f"\n ┌─ {ANSI_BOLD}Análise Matemática do CPF{ANSI_RESET} ──────────────────────")
    print(f" │ Radical Base   : {ANSI_GRAY}{limpo}{ANSI_RESET}")
    print(f" │ 1º Verificador : {ANSI_CYAN}{ANSI_BOLD}{cpf[9]}{ANSI_RESET}")
    print(f" │ 2º Verificador : {ANSI_CYAN}{ANSI_BOLD}{cpf[10]}{ANSI_RESET}")
    print(f" │ CPF Estruturado: {ANSI_GREEN}{ANSI_BOLD}{fmt(cpf)}{ANSI_RESET}")
    print(f" └───────────────────────────────────────────────────")


# ── JSON parser ───────────────────────────────────────────────────────────────

def _parse_json(data: dict) -> tuple[bool, str]:
    total = data.get("totalRegistros", 0)
    records = data.get("registros", [])
    name = ""
    if records:
        raw = records[0].get("nome", "")
        name = raw.title() if raw else ""
    return (total > 0 or bool(records), name)


# ── Modo 1: API direta ────────────────────────────────────────────────────────

async def _probe_api(session: aiohttp.ClientSession) -> bool:
    try:
        async with session.get(
            SEARCH_URL,
            params={"termo": "14345221722", "pagina": 1, "tamanhoPagina": 1, "t": STATIC_TOKEN},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status == 200:
                ct = resp.headers.get("Content-Type", "")
                if "json" in ct:
                    data = await resp.json()
                    return "registros" in data or "totalRegistros" in data
    except Exception:
        pass
    return False


async def _query_api(
    session: aiohttp.ClientSession,
    sem: asyncio.Semaphore,
    idx: int,
    cpf: str,
    total: int,
    results: list,
    lock: asyncio.Lock,
) -> None:
    async with sem:
        formatted = fmt(cpf)
        found, name = False, ""
        try:
            async with session.get(
                SEARCH_URL,
                params={
                    "termo": cpf,
                    "letraInicial": "",
                    "pagina": 1,
                    "tamanhoPagina": 10,
                    "t": STATIC_TOKEN,
                },
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 200:
                    ct = resp.headers.get("Content-Type", "")
                    if "json" in ct:
                        found, name = _parse_json(await resp.json())
        except Exception:
            pass

        async with lock:
            if found:
                results.append({"cpf": formatted, "nome": name})
                print(f" [{idx:04d}/{total}] {formatted} {ANSI_GREEN}✓ HIT{ANSI_RESET} — {ANSI_BOLD}{name or 'Nome omitido'}{ANSI_RESET}")
            else:
                print(f" [{idx:04d}/{total}] {ANSI_GRAY}{formatted} ... n/a{ANSI_RESET}")


async def run_api(candidates: list[str], workers: int) -> list[dict]:
    total = len(candidates)
    results: list[dict] = []
    lock = asyncio.Lock()
    sem = asyncio.Semaphore(workers)

    conn = aiohttp.TCPConnector(limit=workers * 2, ssl=False)
    async with aiohttp.ClientSession(headers=_API_HEADERS, connector=conn) as session:
        tasks = [
            _query_api(session, sem, idx, cpf, total, results, lock)
            for idx, cpf in enumerate(candidates, 1)
        ]
        await asyncio.gather(*tasks)

    return results


# ── Modo 2: Playwright ────────────────────────────────────────────────────────

async def _query_playwright(browser, cpf: str, sem: asyncio.Semaphore, debug: bool) -> tuple[bool, str]:
    async with sem:
        captured: dict = {}
        ready = asyncio.Event()

        context = await browser.new_context(
            user_agent=_API_HEADERS["User-Agent"],
            viewport={"width": 1280, "height": 800},
            locale="pt-BR",
            timezone_id="America/Sao_Paulo",
            extra_http_headers={"Accept-Language": "pt-BR,pt;q=0.9"},
        )
        await context.add_init_script(_STEALTH_JS)
        page = await context.new_page()

        async def block_route(route):
            if route.request.resource_type in _BLOCK_TYPES:
                await route.abort()
            else:
                await route.continue_()

        await page.route("**/*", block_route)

        async def on_response(response):
            if "busca.portaldatransparencia.gov.br" in response.url and response.status == 200:
                try:
                    data = await response.json()
                    captured["json"] = data
                    ready.set()
                except Exception:
                    pass

        page.on("response", on_response)

        await page.goto(
            f"{PORTAL_BASE}/pessoa-fisica/busca/lista?termo={cpf}&pagina=1&tamanhoPagina=10",
            wait_until="domcontentloaded",
        )

        try:
            btn = await page.wait_for_selector(
                'button[aria-label="Enviar dados do formulário de busca"]',
                timeout=10_000,
            )
            await btn.click()
        except Exception:
            pass

        try:
            await asyncio.wait_for(ready.wait(), timeout=20.0)
        except asyncio.TimeoutError:
            pass

        if debug and not _debug_saved.is_set():
            _debug_saved.set()
            html = await page.content()
            with open("debug.html", "w", encoding="utf-8") as f:
                f.write(html)
            if "json" in captured:
                with open("debug.json", "w", encoding="utf-8") as f:
                    json.dump(captured["json"], f, ensure_ascii=False, indent=2)

        await page.close()
        await context.close()

        if "json" in captured:
            return _parse_json(captured["json"])
        return (False, "")


async def run_playwright(candidates: list[str], workers: int, debug: bool) -> list[dict]:
    total = len(candidates)
    results: list[dict] = []
    lock = asyncio.Lock()
    sem = asyncio.Semaphore(workers)

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(headless=True, channel="chrome")
        except Exception:
            browser = await p.chromium.launch(headless=True)

        async def process(idx: int, cpf: str):
            formatted = fmt(cpf)
            found, name = await _query_playwright(browser, cpf, sem, debug)
            async with lock:
                if found:
                    results.append({"cpf": formatted, "nome": name})
                    print(f" [{idx:04d}/{total}] {formatted} {ANSI_GREEN}✓ HIT{ANSI_RESET} — {ANSI_BOLD}{name or 'Nome omitido'}{ANSI_RESET}")
                else:
                    print(f" [{idx:04d}/{total}] {ANSI_GRAY}{formatted} ... n/a{ANSI_RESET}")

        await asyncio.gather(*[process(idx, cpf) for idx, cpf in enumerate(candidates, 1)])
        await browser.close()

    return results


# ── Output ────────────────────────────────────────────────────────────────────

def _save(mask: str, results: list[dict], total: int) -> None:
    results.sort(key=lambda r: r["cpf"])
    output_file = mask.replace("/", "_") + ".txt"
    
    with open(output_file, "w", encoding="utf-8") as f:
        f.write("zcpf-finder — mapeamento via mascara\n")
        f.write(f"Alvo     : {mask}\n")
        f.write(f"Execucao : {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}\n")
        f.write(f"Métricas : {len(results)} hits de {total} combinacoes\n")
        f.write("=" * 60 + "\n\n")
        for r in results:
            line = r["cpf"] + (f" — {r['nome']}" if r["nome"] else "")
            f.write(line + "\n")
        if not results:
            f.write("Nenhum registro validado no portal.\n")
            
    print(f"[SUCESSO] Mapeamento finalizado! Encontrados {ANSI_BOLD}{len(results)}/{total}{ANSI_RESET} registros.")
    print(f" 📂 Resultados consolidados em: {ANSI_CYAN}{ANSI_BOLD}{output_file}{ANSI_RESET}\n")


# ── Opção 2: Fluxo Sequenciador por Máscara ────────────────────────────────────

async def cmd_varrer_mascara(mask: str, workers: int, force_pw: bool, debug: bool):
    candidates = generate_candidates(mask)
    if not candidates:
        return []

    total = len(candidates)

    if force_pw:
        use_api = False
    else:
        print(f" {ANSI_YELLOW}⏳ Sincronizando e testando barramento com API...{ANSI_RESET}", end="", flush=True)
        conn = aiohttp.TCPConnector(ssl=False)
        async with aiohttp.ClientSession(headers=_API_HEADERS, connector=conn) as s:
            use_api = await _probe_api(s)
        print("\r" + " " * 55 + "\r", end="", flush=True)

    mode_str = f"{ANSI_CYAN}API Direta (Alta Performance){ANSI_RESET}" if use_api else f"{ANSI_YELLOW}Navegador Emulado Playwright (Anti-Bot){ANSI_RESET}"
    final_workers = workers if use_api else min(workers, 5)

    print(f" ┌─ {ANSI_BOLD}Parâmetros Injetados no Engine{ANSI_RESET} ────────────────")
    print(f" │ Barramento : {mode_str}")
    print(f" │ Máscara    : {ANSI_GREEN}{mask}{ANSI_RESET}")
    print(f" │ Amostragem : {ANSI_BOLD}{total} combinações encontradas{ANSI_RESET}")
    print(f" │ Workers    : {ANSI_BOLD}{final_workers} threads simultâneas{ANSI_RESET}")
    print(f" └───────────────────────────────────────────────────\n")

    if not use_api and not PLAYWRIGHT_OK:
        exibir_erro("A API direta está indisponível no momento e o motor Playwright não foi localizado.")
        return []

    if use_api:
        results = await run_api(candidates, final_workers)
    else:
        results = await run_playwright(candidates, final_workers, debug)

    _save(mask, results, total)
    return results


# ── Menu de Controle Interativo (Mantido por segurança) ───────────────────────

def menu_principal():
    while True:
        exibir_cabecalho()
        print(f" [{ANSI_CYAN}1{ANSI_RESET}] Calcular dígitos verificadores de um CPF (Fornecer 9 dígitos)")
        print(f" [{ANSI_CYAN}2{ANSI_RESET}] Localizar CPFs e nomes correspondentes por Máscara")
        print(f" [{ANSI_CYAN}3{ANSI_RESET}] Inicializar Servidor Web Flask (Modo Interface Site)")
        print(f" [{ANSI_CYAN}0{ANSI_RESET}] Encerrar aplicação")
        print(f"\n ══════════════════════════════════════════════════════════")
        
        try:
            opcao = input(f" {ANSI_BOLD}Selecione uma opção de comando:{ANSI_RESET} ").strip()
            if opcao == "1":
                nove = input(f"\n Forneça os 9 primeiros dígitos numéricos: ").strip()
                cmd_calcular(nove)
                input(f"\nPressione {ANSI_GRAY}[Enter]{ANSI_RESET} para retornar ao menu...")
            elif opcao == "2":
                mask = input(f"\n Insira a máscara alvo (Ex: XXX.452.217-XX): ").strip()
                workers_in = input(f" Quantidade de Workers paralelas {ANSI_GRAY}[Padrão: 20]{ANSI_RESET}: ").strip()
                workers = int(workers_in) if workers_in.isdigit() else 20
                force_pw_in = input(f" Forçar emulação via Playwright? (s/{ANSI_BOLD}N{ANSI_RESET}): ").strip().lower()
                force_pw = force_pw_in == 's'
                print("")
                asyncio.run(cmd_varrer_mascara(mask, workers, force_pw, debug=False))
                input(f"Pressione {ANSI_GRAY}[Enter]{ANSI_RESET} para retornar ao menu...")
            elif opcao == "3":
                run_flask()
                break
            elif opcao == "0":
                break
        except (KeyboardInterrupt, SystemExit):
            break


# ── IMPLEMENTAÇÃO DO FLASK (SEU ACESSÓRIO WEB) ───────────────────────────────

import os
from flask import Flask, render_template_string, request, jsonify

flask_app = Flask("Oi_lembrwbde_mim_api")

@flask_app.route("/")
def index():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    html_path = os.path.join(base_dir, "index.html")
    try:
        with open(html_path, "r", encoding="utf-8") as f:
            return render_template_string(f.read())
    except FileNotFoundError:
        return "<h3>[ERRO] Arquivo 'index.html' não encontrado no diretório!</h3>", 404

@flask_app.route("/api/calcular", methods=["POST"])
def api_calcular():
    data = request.json or {}
    limpo = re.sub(r"\D", "", data.get("cpf", ""))
    
    if len(limpo) != 9:
        return jsonify({"success": False, "error": "Informe exatamente 9 dígitos."})
        
    cpf = _build_cpf(limpo)
    if cpf is None:
        return jsonify({"success": False, "error": "Sequência de dígitos inválida."})
        
    return jsonify({
        "success": True,
        "radical": limpo,
        "d1": cpf[9],
        "d2": cpf[10],
        "completo": fmt(cpf)
    })

@flask_app.route("/api/varrer", methods=["POST"])
def api_varrer():
    data = request.json or {}
    mask = data.get("mask", "").strip()
    workers = int(data.get("workers", 20))
    force_pw = bool(data.get("force_pw", False))
    
    candidates = generate_candidates(mask)
    if not candidates:
        return jsonify({"success": False, "error": "Máscara inválida para processamento estrutural."})
        
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        results = loop.run_until_complete(cmd_varrer_mascara(mask, workers, force_pw, debug=False))
    finally:
        loop.close()
        
    return jsonify({
        "success": True,
        "total": len(candidates),
        "resultados": results
    })

def run_flask():
    # O Render injeta a porta automaticamente na variável de ambiente PORT
    porta = int(os.environ.get("PORT", 5000))
    flask_app.run(host="0.0.0.0", port=porta, debug=False, use_reloader=False)


# ── GATILHO DIRETO PARA O FLASK ───────────────────────────────────────────────

if __name__ == "__main__":
    # Agora o script ignora o input do terminal e sobe o Flask direto!
    run_flask()
