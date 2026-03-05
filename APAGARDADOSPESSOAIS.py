"""
share.py — Prepara o projecto para partilhar com outra pessoa.
Apaga todos os ficheiros pessoais. Corre antes de copiar/zipar a pasta.
"""

from pathlib import Path

BASE = Path(__file__).parent

PERSONAL_FILES = [
    "token.json",
    "works.db",
    "action_log.json",
    "user_config.json",
]

print("\n🧹 A preparar projecto para partilha...\n")

deleted = []
skipped = []

for filename in PERSONAL_FILES:
    f = BASE / filename
    if f.exists():
        f.unlink()
        deleted.append(filename)
        print(f"  ✅ Apagado: {filename}")
    else:
        skipped.append(filename)
        print(f"  ℹ️  Não existe (ok): {filename}")

print(f"""
─────────────────────────────────────────
✅ Pronto para partilhar!

Apagados : {len(deleted)} ficheiro(s)
Ignorados: {len(skipped)} (já não existiam)

O que podes partilhar agora:
  • gmail_cleanup.py
  • credentials.json
  • APAGARDADOSPESSOAIS.py
  • README.md

O que a outra pessoa precisa de fazer:
  1. Ter Python instalado
  2. pip install -r requirements.txt (se existir) ou instalar dependências
  3. Correr: python gmail_cleanup.py
  4. Seguir o Setup (comando S) para ligar ao Gmail dela
─────────────────────────────────────────
""")
