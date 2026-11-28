"""Presence of authenticated HYPE Client sessions: server-authoritative identity.

Version and installed-client claims are informational only and NEVER grant
permissions to any module. No IP addresses or third-party mod lists are stored.
"""
from datetime import datetime, timedelta, timezone
import hmac
import hashlib

def identificador_presenca(email, segredo):
    """Pseudônimo opaco para atualizar o painel, sem expor e-mail no HTML/JSON."""
    email = str(email or '').strip().casefold()
    if not email or not segredo:
        return None
    chave = segredo.encode('utf-8') if isinstance(segredo, str) else bytes(segredo)
    return hmac.new(chave, ('hype-presenca:' + email).encode('utf-8'),
                    hashlib.sha256).hexdigest()[:24]


ONLINE_TIMEOUT = timedelta(seconds=180)
MAX_CLIENT_VERSION = 80


def validar_heartbeat(dados):
    if not isinstance(dados, dict):
        raise ValueError("Envie um objeto JSON válido.")
    versao = dados.get("versao_cliente")
    if not isinstance(versao, str) or not (1 <= len(versao) <= MAX_CLIENT_VERSION):
        raise ValueError("Versão do HYPE Client inválida.")
    if any(ord(c) < 32 or ord(c) > 126 for c in versao):
        raise ValueError("Versão do HYPE Client inválida.")
    # Avoid trusting arbitrary client-reported installed mods. Only the HYPE
    # Client itself is attested by reaching this endpoint from its session.
    return {"versao_cliente": versao, "mods_reportados": ["hypeclient"]}


def calcular_presenca(registro, agora=None):
    """Status from heartbeat age, never from a browser flag or client clock."""
    if not registro:
        return {"situacao": "sem_dados", "online": False, "ultimo_sinal_em": None,
                "versao_cliente": None}
    agora = agora or datetime.now(timezone.utc)
    data = registro.get("ultimo_sinal_em")
    try:
        if isinstance(data, str):
            instante = datetime.fromisoformat(data.replace("Z", "+00:00"))
        elif isinstance(data, datetime):
            instante = data
        else:
            raise ValueError()
        if instante.tzinfo is None:
            raise ValueError()
        instante = instante.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return {"situacao": "sem_dados", "online": False, "ultimo_sinal_em": None,
                "versao_cliente": None}
    versao = registro.get("versao_cliente")
    online = timedelta(seconds=-30) <= agora - instante <= ONLINE_TIMEOUT
    return {
        "situacao": "online" if online else "offline",
        "online": online,
        "ultimo_sinal_em": instante.isoformat(),
        "versao_cliente": versao if isinstance(versao, str) else None,
    }
