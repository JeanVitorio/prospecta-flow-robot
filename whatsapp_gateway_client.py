"""Cliente HTTP do gateway local do WhatsApp Web."""

from __future__ import annotations

import json
import os
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from app_paths import data_path

# O runner publica aqui o endereço atual do serviço. Sem isso, um agente já
# aberto continuaria chamando a porta antiga depois de o serviço reabrir.
ARQUIVO_ENDERECO = ("dados_whatsapp", "gateway.json")


def publicar_endereco(url: str, token: str) -> None:
    """Grava o endereço atual do serviço para os agentes em execução."""
    destino = data_path(*ARQUIVO_ENDERECO)
    destino.write_text(
        json.dumps({"url": url, "token": token}), encoding="utf-8"
    )


def _ler_endereco() -> dict[str, str]:
    try:
        dados = json.loads(data_path(*ARQUIVO_ENDERECO).read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return dados if isinstance(dados, dict) else {}


class ClienteGateway:
    """Cliente HTTP restrito ao gateway local iniciado pelo runner."""

    def __init__(self) -> None:
        self._carregar()

    def _carregar(self) -> None:
        publicado = _ler_endereco()
        self.url = str(
            publicado.get("url") or os.getenv("WHATSAPP_GATEWAY_URL", "")
        ).rstrip("/")
        self.token = str(
            publicado.get("token") or os.getenv("WHATSAPP_GATEWAY_TOKEN", "")
        )
        if not self.url or not self.token:
            raise RuntimeError("Gateway WhatsApp não foi iniciado pelo runner.")

    def conectar(self, session_id: str) -> dict[str, Any]:
        return self._post("/sessions/connect", {"session_id": session_id})

    def status(self, session_id: str) -> dict[str, Any]:
        return self._post("/sessions/status", {"session_id": session_id})

    def desconectar(self, session_id: str) -> dict[str, Any]:
        return self._post("/sessions/logout", {"session_id": session_id})

    def enviar(
        self, session_id: str, telefone: str, mensagem: str
    ) -> dict[str, Any]:
        return self._post(
            "/messages/send",
            {
                "session_id": session_id,
                "phone": telefone,
                "message": mensagem,
            },
        )

    def _post(self, caminho: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return self._chamar(caminho, payload)
        except RuntimeError:
            # O serviço pode ter reaberto em outra porta: recarrega e tenta
            # mais uma vez antes de desistir.
            endereco_anterior = (self.url, self.token)
            self._carregar()
            if (self.url, self.token) == endereco_anterior:
                raise
            return self._chamar(caminho, payload)

    def _chamar(self, caminho: str, payload: dict[str, Any]) -> dict[str, Any]:
        request = Request(
            f"{self.url}{caminho}",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=90) as resposta:
                dados = json.load(resposta)
        except HTTPError as erro:
            try:
                detalhe = json.load(erro).get("error", "Falha no gateway.")
            except (ValueError, AttributeError):
                detalhe = "Falha no gateway."
            raise RuntimeError(str(detalhe)) from erro
        except (URLError, TimeoutError, OSError, ValueError) as erro:
            raise RuntimeError("Gateway WhatsApp indisponível.") from erro
        return dados if isinstance(dados, dict) else {}
