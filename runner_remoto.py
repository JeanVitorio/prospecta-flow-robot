"""Executor independente para comandos enviados pelo Supabase."""

from __future__ import annotations

import ctypes
import os
import platform
import socket
import threading
import time
import logging
from typing import Any, Callable

import bot_config
import bot_repository
import message_repository
from atualizador import Atualizador
from app_session import usuario_sessao
from execucao_bot import bloquear_energia, liberar_energia
from painel_processos import GerenciadorProcessos
from whatsapp_gateway_process import GatewayWhatsApp

LOG = logging.getLogger("prospecta_runner")
MUTEX_NAME = r"Local\ProspectaFlow.Runner"
ERROR_ALREADY_EXISTS = 183
# A Web considera o PC online com batidas recentes: o sinal vai em uma thread
# própria para nenhuma consulta lenta deixar o computador sumir da lista.
INTERVALO_HEARTBEAT = 30
# Ciclos seguidos sem resposta do serviço do WhatsApp antes de reabri-lo.
MAX_FALHAS_GATEWAY = 6
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)


class RunnerRemoto:
    """Mantém uma máquina disponível para iniciar bots sem depender do painel."""

    def __init__(self) -> None:
        hostname = socket.gethostname() or platform.node() or "executor"
        usuario_id = usuario_sessao()
        runner_padrao = (
            f"{usuario_id}:{hostname}" if usuario_id else hostname
        )
        self.runner_id = os.getenv(
            "PROSPECTA_RUNNER_ID", runner_padrao
        ).strip()
        if not self.runner_id:
            raise RuntimeError("PROSPECTA_RUNNER_ID não pode ser vazio.")
        self.ambiente = os.getenv(
            "PROSPECTA_RUNNER_ENV",
            "render" if os.getenv("RENDER") else "local",
        ).strip()
        self.nome = os.getenv("PROSPECTA_RUNNER_NAME", hostname).strip()
        self.processos = GerenciadorProcessos(self.runner_id)
        self._requisicoes_confirmadas: set[str] = set()
        self.gateway = GatewayWhatsApp(LOG)
        self.gateway_ativo = False
        self._falhas_gateway = 0
        self.atualizador = Atualizador(LOG)
        self._instalador_pendente = None

    def executar(self) -> None:
        os.environ["PROSPECTA_RUNNER_ID"] = self.runner_id
        os.environ["PROSPECTA_RUNNER_ENV"] = self.ambiente
        # O executor é quem trabalha sozinho: enquanto ele estiver de pé, o
        # computador não pode suspender e parar os agentes no meio.
        bloquear_energia(manter_tela=False)
        self.gateway_ativo = self.gateway.iniciar()
        parar_heartbeat = threading.Event()
        threading.Thread(
            target=self._ciclo_heartbeat,
            args=(parar_heartbeat,),
            name="heartbeat-runner",
            daemon=True,
        ).start()
        try:
            while True:
                intervalo = 10
                try:
                    # Reafirma a trava: um pedido de suspensão do Windows
                    # pode limpar o estado desta thread.
                    bloquear_energia(manter_tela=False)
                    self._etapa(self._atualizar_identidade)
                    # Cada etapa é isolada: uma tabela sem acesso não pode
                    # impedir as demais etapas nem as atualizações.
                    self._etapa(self._garantir_gateway)
                    self._etapa(self._processar_comandos)
                    self._etapa(self._processar_comandos_mensagens)
                    self.processos.limpar_finalizados()
                    self._instalador_pendente = (
                        self._instalador_pendente
                        or self.atualizador.check_if_due()
                    )
                    if (
                        self._instalador_pendente
                        and not self.processos.possui_ativos()
                        and self.atualizador.schedule_install(
                            self._instalador_pendente
                        )
                    ):
                        LOG.info("Atualização agendada; encerrando versão atual.")
                        return
                except bot_repository.ErroPersistencia as erro:
                    LOG.warning("Supabase indisponível; nova tentativa em breve: %s", erro)
                except Exception:
                    LOG.exception("Ciclo do executor falhou; tentando de novo.")
                time.sleep(intervalo)
        except KeyboardInterrupt:
            LOG.info("Encerramento do executor solicitado.")
        finally:
            parar_heartbeat.set()
            self.gateway.parar()
            liberar_energia()
            try:
                self._registrar("offline")
            except bot_repository.ErroPersistencia:
                pass

    def _ciclo_heartbeat(self, parar: threading.Event) -> None:
        """Avisa a Web, sem parar, que este PC está disponível."""
        while True:
            self._etapa(self._registrar, "online")
            if parar.wait(INTERVALO_HEARTBEAT):
                return

    @staticmethod
    def _etapa(funcao: Callable[..., Any], *args: Any) -> bool:
        """Executa uma etapa do ciclo e informa se ela terminou sem falha."""
        try:
            funcao(*args)
            return True
        except bot_repository.ErroPersistencia as erro:
            LOG.warning("Supabase indisponível; nova tentativa em breve: %s", erro)
            return False
        except Exception:
            # Uma etapa com defeito não pode encerrar o executor: sem isso o PC
            # continua online no painel enquanto nenhum comando é atendido.
            LOG.exception("Etapa do executor falhou; o ciclo continua.")
            return False

    def _atualizar_identidade(self) -> None:
        usuario_id = usuario_sessao()
        if not usuario_id or self.runner_id.startswith(f"{usuario_id}:"):
            return
        hostname = socket.gethostname() or platform.node() or "executor"
        self.runner_id = f"{usuario_id}:{hostname}"
        os.environ["PROSPECTA_RUNNER_ID"] = self.runner_id
        self.processos = GerenciadorProcessos(self.runner_id)

    def _processar_comandos(self) -> None:
        for controle in bot_repository.listar_comandos_runner(self.runner_id):
            bot_id = str(controle.get("bot_id", ""))
            requisicao = str(controle.get("request_id", ""))
            comando = str(controle.get("command", "")).casefold()
            if not bot_id or not requisicao:
                continue
            try:
                config = bot_config.carregar_config(bot_id)
                if not config:
                    continue
                if comando == "rodando":
                    self.processos.iniciar(
                        config["slug"], registrar_comando=False
                    )
                if requisicao not in self._requisicoes_confirmadas:
                    bot_repository.confirmar_comando(bot_id, requisicao)
                    self._requisicoes_confirmadas.add(requisicao)
            except Exception:
                # Um agente com defeito não impede os outros de iniciar.
                LOG.exception("Comando do agente %s não pôde ser atendido.", bot_id)

    def _processar_comandos_mensagens(self) -> None:
        for controle in message_repository.listar_comandos_runner(
            self.runner_id
        ):
            bot_id = str(controle.get("bot_id", ""))
            requisicao = str(controle.get("request_id", ""))
            comando = str(controle.get("command", "")).casefold()
            if not bot_id or not requisicao:
                continue
            if requisicao in self._requisicoes_confirmadas:
                continue
            try:
                self._atender_comando_mensagens(bot_id, requisicao, comando)
            except Exception:
                LOG.exception(
                    "Comando do agente de WhatsApp %s não pôde ser atendido.",
                    bot_id,
                )

    def _atender_comando_mensagens(
        self, bot_id: str, requisicao: str, comando: str
    ) -> None:
        config = message_repository.carregar_config(bot_id)
        if not config:
            message_repository.confirmar_comando(bot_id, requisicao)
            self._requisicoes_confirmadas.add(requisicao)
            return
        session_id = str(config.get("whatsapp_session_id") or "")
        provider = message_repository.obter_provider(config)
        if provider not in message_repository.PROVIDERS_SUPORTADOS:
            LOG.error("Comando de mensagens ignorado: provider não suportado.")
            self._relatar_sessao(
                session_id, "Transporte de WhatsApp não suportado neste aplicativo."
            )
            message_repository.confirmar_comando(bot_id, requisicao)
            self._requisicoes_confirmadas.add(requisicao)
            return
        if provider == message_repository.PROVIDER_WHATSAPP_WEB:
            # O serviço pode ter caído depois da abertura: sem religar aqui, o
            # QR Code nunca aparece e a tela fica esperando sem explicação.
            self._garantir_gateway()
            if not self.gateway_ativo:
                self._relatar_sessao(
                    session_id,
                    "O serviço de WhatsApp não abriu neste computador. "
                    "Feche e abra o LeadFlow novamente.",
                )
                return
        if comando == "rodando":
            self.processos.iniciar_mensagens(str(config["slug"]))
            if session_id:
                self._anunciar_conexao(session_id)
        message_repository.confirmar_comando(bot_id, requisicao)
        self._requisicoes_confirmadas.add(requisicao)

    def _garantir_gateway(self) -> None:
        """Religa o serviço do WhatsApp sem derrubar sessão em uso.

        Ler o QR Code ocupa o serviço por vários segundos. Reiniciar nesse
        momento mata a conexão que o usuário está fazendo, então só o processo
        encerrado reinicia na hora; silêncio prolongado espera o agente parar.
        """
        if not self.gateway.processo_vivo():
            self._falhas_gateway = 0
            self._reabrir_gateway()
            return
        if self.gateway.esta_saudavel():
            self._falhas_gateway = 0
            self.gateway_ativo = True
            return
        self._falhas_gateway += 1
        if (
            self._falhas_gateway < MAX_FALHAS_GATEWAY
            or self.processos.possui_ativos()
        ):
            return
        self._falhas_gateway = 0
        self._reabrir_gateway()

    def _reabrir_gateway(self) -> None:
        self.gateway.parar()
        self.gateway_ativo = self.gateway.iniciar()
        if self.gateway_ativo:
            LOG.info("Serviço do WhatsApp reaberto.")

    def _anunciar_conexao(self, session_id: str) -> None:
        """Mostra na Web que o pedido chegou, antes do QR Code aparecer."""
        try:
            message_repository.atualizar_sessao(
                session_id,
                {
                    "status": "connecting",
                    "runner_id": self.runner_id,
                    "last_error": None,
                },
            )
        except bot_repository.ErroPersistencia as erro:
            LOG.warning("Estado inicial da sessão não registrado: %s", erro)

    def _relatar_sessao(self, session_id: str, mensagem: str) -> None:
        """Leva o motivo da falha para a tela, em vez de deixar o usuário esperando."""
        LOG.error("%s", mensagem)
        if not session_id:
            return
        try:
            message_repository.atualizar_sessao(
                session_id,
                {
                    "status": "error",
                    "runner_id": self.runner_id,
                    "last_error": mensagem[:500],
                },
            )
        except bot_repository.ErroPersistencia as erro:
            LOG.warning("Falha da sessão não registrada: %s", erro)

    def _registrar(self, status: str) -> None:
        metadata: dict[str, Any] = {
            "hostname": socket.gethostname(),
            "sistema": platform.system(),
            "versao_python": platform.python_version(),
            "whatsapp_gateway": self.gateway_ativo,
        }
        bot_repository.registrar_runner(
            self.runner_id,
            self.nome,
            self.ambiente,
            metadata,
            status,
        )


def _adquirir_instancia_unica() -> int | None:
    """Mantém somente um Runner ativo na sessão atual do Windows."""
    if os.name != "nt":
        return 1
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


def main() -> None:
    handle = _adquirir_instancia_unica()
    if handle is None:
        LOG.info("O Runner já está ativo nesta sessão.")
        return
    try:
        RunnerRemoto().executar()
    finally:
        if os.name == "nt":
            ctypes.windll.kernel32.CloseHandle(handle)


if __name__ == "__main__":
    main()
