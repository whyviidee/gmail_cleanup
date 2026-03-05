"""
updategmail.py — Processar emails novos rapidamente.
Lê apenas emails sem labels (não processados) e corre os comandos escolhidos.

⚠️  ATENÇÃO: Corre gmail_cleanup.py primeiro para fazer o setup completo.
"""

import sys
from pathlib import Path

BASE = Path(__file__).parent

# ── Verificar setup antes de tudo ────────────────────────────────────
def check_setup():
    missing = []
    if not (BASE / "credentials.json").exists():
        missing.append("credentials.json (credenciais Google)")
    if not (BASE / "token.json").exists():
        missing.append("token.json (autenticação Gmail)")
    if not (BASE / "user_config.json").exists():
        missing.append("user_config.json (perfil do utilizador)")

    if missing:
        print("\n╔═══════════════════════════════════════════════════════════╗")
        print("║  ⚠️  SETUP INCOMPLETO                                      ║")
        print("╚═══════════════════════════════════════════════════════════╝")
        print("\n  Falta completar a configuração inicial. Ficheiros em falta:")
        for m in missing:
            print(f"    ✗ {m}")
        print("""
  → Corre primeiro: python gmail_cleanup.py
  → No menu, escolhe S (Setup & Onboarding) e segue os passos.
  → Depois volta a correr este script.
""")
        sys.exit(1)

check_setup()

# ── Importar funções do script principal ─────────────────────────────
sys.path.insert(0, str(BASE))
from gmail_cleanup import (
    authenticate,
    fetch_messages,
    cmd_organizar,
    cmd_prioridade,
    cmd_auto_reply,
    load_user_config,
    PARALLEL_FETCH,
)

# ─────────────────────────────────────────────────────────────────────

def count_unlabeled(service):
    """Conta emails na inbox sem nenhum label de utilizador."""
    msgs = fetch_messages(service, "in:inbox -has:userlabels", max_results=500)
    return len(msgs)

def main():
    print("\n╔═══════════════════════════════════════════════════════════╗")
    print("║  📬 UPDATE GMAIL — Processar emails novos                 ║")
    print("╚═══════════════════════════════════════════════════════════╝")

    cfg = load_user_config()
    name = cfg.get("name", "")
    if name:
        print(f"\n  Olá, {name.split()[0]}!")

    print("\n  A ligar ao Gmail...")
    service = authenticate()

    # Contar emails por processar
    print("  A verificar emails novos...")
    unlabeled_count = count_unlabeled(service)

    if unlabeled_count == 0:
        print("\n  ✅ Tudo em dia — nenhum email novo por processar!")
        input("\n  Enter para sair...")
        return

    print(f"\n  📨 {unlabeled_count} emails novos sem labels encontrados.\n")

    print("  O que queres fazer?\n")
    print("  A — Correr tudo  (Organizar → Prioridade → Rascunhos de resposta)")
    print("  1 — Só organizar em categorias")
    print("  2 — Só classificar prioridade (Reply / Action / FYI)")
    print("  3 — Só gerar rascunhos de resposta")
    print("  Q — Sair\n")

    choice = input("  Escolha: ").strip().upper()

    limit = min(unlabeled_count, 500)

    if choice == "A":
        print(f"\n  A correr tudo em {limit} emails...\n")
        cmd_organizar(service, limit)
        cmd_prioridade(service, limit)
        cmd_auto_reply(service, 50)
    elif choice == "1":
        cmd_organizar(service, limit)
    elif choice == "2":
        cmd_prioridade(service, limit)
    elif choice == "3":
        cmd_auto_reply(service, 50)
    elif choice == "Q":
        print("\n  Até logo!")
        return
    else:
        print("\n  Opção inválida.")
        return

    print("\n  ✅ Feito! Abre o Gmail para ver os resultados.")
    input("\n  Enter para sair...")

if __name__ == "__main__":
    main()
