"""Gerencia o gateway local e isolado do WhatsApp Web."""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from app_paths import data_path, resource_path
from whatsapp_gateway_client import publicar_endereco


def _primeira_porta_livre(inicial: int, tentativas: int = 20) -> int:
    """Procura uma porta local disponível a partir da configurada."""
    for porta in range(inicial, inicial + tentativas):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sonda:
            try:
                sonda.bind(("127.0.0.1", porta))
            except OSError:
                continue
        return porta
    return inicial


class GatewayWhatsApp:
    """Mantém um único processo Node disponível para todos os bots."""

    def __init__(self, logger: logging.Logger) -> None:
        self.log = logger
        self.pasta = resource_path("whatsapp_gateway")
        self.processo: subprocess.Popen[str] | None = None
        self.arquivo_log = None
        self.porta = int(os.getenv("WHATSAPP_GATEWAY_PORT", "32145"))
        self.token = secrets.token_urlsafe(32)
        self.url = f"http://127.0.0.1:{self.porta}"

    def iniciar(self) -> bool:
        configured_node = os.getenv("PROSPECTA_NODE_BIN", "").strip()
        node = (
            configured_node
            if configured_node and Path(configured_node).is_file()
            else shutil.which("node")
        )
        if not node:
            self.log.error(
                "Node.js não encontrado; agentes de WhatsApp permanecerão indisponíveis."
            )
            return False
        if not (self.pasta / "node_modules").exists():
            self.log.error(
                "Dependências do gateway ausentes. Execute npm install em %s.",
                self.pasta,
            )
            return False

        # Um gateway antigo pode ainda estar com a porta: procura a próxima livre
        # em vez de encerrar na inicialização.
        self.porta = _primeira_porta_livre(self.porta)
        self.url = f"http://127.0.0.1:{self.porta}"
        ambiente = os.environ.copy()
        ambiente.update(
            WHATSAPP_GATEWAY_PORT=str(self.porta),
            WHATSAPP_GATEWAY_TOKEN=self.token,
            WHATSAPP_SESSION_PATH=str(data_path("dados_whatsapp")),
            WHATSAPP_GATEWAY_PARENT_PID=str(os.getpid()),
        )
        os.environ["WHATSAPP_GATEWAY_URL"] = self.url
        os.environ["WHATSAPP_GATEWAY_TOKEN"] = self.token
        self.arquivo_log = data_path("logs", "whatsapp_gateway.log").open(
            "a", encoding="utf-8", buffering=1
        )
        # No Windows, mantém o gateway em segundo plano sem abrir um console.
        creation_flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if os.name == "nt"
            else 0
        )
        self.processo = subprocess.Popen(
            [node, "server.js"],
            cwd=self.pasta,
            env=ambiente,
            stdin=subprocess.DEVNULL,
            stdout=self.arquivo_log,
            stderr=subprocess.STDOUT,
            text=True,
            creationflags=creation_flags,
        )
        for _ in range(40):
            if self.processo.poll() is not None:
                self.log.error("O gateway WhatsApp encerrou durante a inicialização.")
                return False
            if self._saudavel(timeout=1):
                # Agentes já abertos leem daqui para achar a porta atual.
                publicar_endereco(self.url, self.token)
                self.log.info("Gateway WhatsApp local iniciado.")
                return True
            time.sleep(0.5)
        self.log.error("Gateway WhatsApp não respondeu dentro do tempo esperado.")
        self.parar()
        return False

    def processo_vivo(self) -> bool:
        """Informa apenas se o processo do serviço continua aberto."""
        return self.processo is not None and self.processo.poll() is None

    def esta_saudavel(self) -> bool:
        """Confere se o serviço responde agora."""
        return self.processo_vivo() and self._saudavel()

    def parar(self) -> None:
        if self.processo and self.processo.poll() is None:
            self.processo.terminate()
            try:
                self.processo.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.processo.kill()
        self.processo = None
        if self.arquivo_log:
            self.arquivo_log.close()
            self.arquivo_log = None

    def _saudavel(self, timeout: float = 5) -> bool:
        # Abrir uma sessão ocupa o serviço por alguns segundos: uma resposta
        # lenta não pode ser confundida com serviço fora do ar.
        request = Request(
            f"{self.url}/health",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        try:
            with urlopen(request, timeout=timeout) as resposta:
                return json.load(resposta).get("status") == "ok"
        except (URLError, TimeoutError, ValueError, OSError):
            return False
