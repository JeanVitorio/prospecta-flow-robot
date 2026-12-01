"""Motor agendado de mensagens iniciais pelo WhatsApp Web."""

from __future__ import annotations

import logging
import os
import random
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app_paths import data_path
import bot_repository
import message_repository as repositorio
from execucao_bot import criar_logger
from whatsapp_gateway_client import ClienteGateway


DIAS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# O banco pode demorar a responder. Gravar o andamento é informativo: falhar
# nisso não pode derrubar um agente que está enviando normalmente.
MAX_FALHAS_CONTROLE = 5
# O serviço local pode levar alguns segundos para reabrir depois de uma queda.
TENTATIVAS_CONEXAO = 10
ESPERA_ENTRE_CONEXOES = 6


class ParadaMensageiro(Exception):
    """Indica encerramento solicitado pelo controle remoto."""


class MensageiroWhatsApp:
    """Executa uma campanha com envio único por lead e ritmo controlado."""

    def __init__(self, slug: str) -> None:
        config = repositorio.carregar_config(slug)
        if not config:
            raise RuntimeError(f"Agente de WhatsApp '{slug}' não encontrado.")
        self.config = config
        self.bot_id = str(config["id"])
        self.session_id = str(config["whatsapp_session_id"])
        self.runner_id = os.getenv("PROSPECTA_RUNNER_ID", "").strip()
        if not self.runner_id:
            raise RuntimeError("Executor remoto não identificado.")
        pasta = data_path("dados_mensagens", slug)
        self.log = criar_logger(f"mensageiro_{slug}", pasta / "mensageiro.log")
        self.provider = repositorio.obter_provider(config)
        if self.provider not in repositorio.PROVIDERS_SUPORTADOS:
            raise RuntimeError(
                f"Provider de WhatsApp não suportado: {self.provider}."
            )
        self.gateway = ClienteGateway()
        self.fuso = ZoneInfo("America/Sao_Paulo")
        self.proxima_consulta_controle = 0.0
        self.proximo_heartbeat = 0.0
        self.proximo_status_sessao = 0.0
        self.proximo_envio = 0.0
        self.ultimo_estado_sessao: tuple[Any, ...] | None = None
        self.gerador = random.SystemRandom()
        self.falhas_controle = 0

    def executar(self) -> None:
        self._runtime("starting")
        try:
            self._conectar_com_tolerancia()
            self._aguardar_conexao()
            while True:
                self._verificar_controle()
                self._verificar_sessao()
                agora = datetime.now(self.fuso)
                if not dentro_da_agenda(
                    self.config.get("weekly_schedule") or {}, agora
                ):
                    self._runtime_periodico("outside_schedule")
                    self._esperar(30)
                    continue
                if time.monotonic() < self.proximo_envio:
                    self._runtime_periodico(
                        "running",
                        next_send_at=datetime.fromtimestamp(
                            time.time()
                            + self.proximo_envio
                            - time.monotonic(),
                            tz=timezone.utc,
                        ).isoformat(),
                    )
                    self._esperar(
                        min(10, self.proximo_envio - time.monotonic())
                    )
                    continue
                if repositorio.enviados_ultima_hora(self.bot_id) >= int(
                    self.config["max_messages_per_hour"]
                ):
                    self._runtime_periodico("hourly_limit")
                    self._esperar(60)
                    continue

                lead = repositorio.claim_lead(self.bot_id, self.runner_id)
                if not lead:
                    self._runtime_periodico("no_leads")
                    self._esperar(60)
                    continue
                self._processar_lead(lead)
                intervalo = self.gerador.randint(
                    int(self.config["min_interval_seconds"]),
                    int(self.config["max_interval_seconds"]),
                )
                self.proximo_envio = time.monotonic() + intervalo
        except ParadaMensageiro:
            self._runtime("stopped", next_send_at=None, current_lead_id=None)
        except Exception as erro:
            self.log.exception("Falha no motor de mensagens.")
            self._runtime(
                "failed",
                last_error=_mensagem_erro(erro),
                current_lead_id=None,
            )
            raise

    def _conectar_com_tolerancia(self) -> None:
        """O serviço local pode estar reabrindo: espera em vez de desistir."""
        ultimo_erro: Exception | None = None
        for tentativa in range(1, TENTATIVAS_CONEXAO + 1):
            self._verificar_controle()
            try:
                self.gateway = ClienteGateway()
                self.gateway.conectar(self.session_id)
                return
            except Exception as erro:
                ultimo_erro = erro
                self.log.warning(
                    "Serviço do WhatsApp ainda não respondeu (%s/%s): %s",
                    tentativa,
                    TENTATIVAS_CONEXAO,
                    erro,
                )
                self._runtime_periodico(
                    "waiting_gateway", last_error=_mensagem_erro(erro)
                )
                self._esperar(ESPERA_ENTRE_CONEXOES)
        raise RuntimeError(
            "O serviço de WhatsApp deste computador não respondeu. "
            "Feche e abra o LeadFlow e tente de novo."
        ) from ultimo_erro

    def _aguardar_conexao(self) -> None:
        while True:
            self._verificar_controle()
            estado = self.gateway.status(self.session_id)
            forcar = time.monotonic() >= self.proximo_status_sessao
            self._sincronizar_sessao(estado, forcar=forcar)
            if forcar:
                self.proximo_status_sessao = time.monotonic() + 60
            if estado.get("status") == "ready":
                self._runtime("running", last_error=None)
                return
            if estado.get("status") == "error":
                detalhe = str(
                    estado.get("last_error")
                    or "A sessão do WhatsApp falhou."
                )
                raise RuntimeError(detalhe)
            self._runtime_periodico("waiting_qr")
            self._esperar(5)

    def _processar_lead(self, lead: dict[str, Any]) -> None:
        delivery_id = int(lead["delivery_id"])
        claim_token = str(lead["claim_token"])
        self._runtime("running", current_lead_id=lead["lead_id"])
        try:
            mensagem = renderizar_mensagem(
                str(self.config["message_template"]), lead
            )
        except SiteModeloAusente:
            repositorio.finalizar_entrega(
                delivery_id, claim_token, "failed", "site_modelo_ausente"
            )
            self._runtime("running", current_lead_id=None)
            return
        try:
            resposta = self.gateway.enviar(
                self.session_id, str(lead["phone"]), mensagem
            )
            if not resposta.get("exists"):
                repositorio.finalizar_entrega(
                    delivery_id, claim_token, "invalid", "number_not_found"
                )
                self._runtime("running", current_lead_id=None)
                return
            if not resposta.get("sent"):
                repositorio.finalizar_entrega(
                    delivery_id, claim_token, "failed", "send_not_confirmed"
                )
                self._runtime("running", current_lead_id=None)
                return
            repositorio.finalizar_entrega(
                delivery_id, claim_token, "sent"
            )
            self._runtime(
                "running",
                current_lead_id=None,
                last_sent_at=datetime.now(timezone.utc).isoformat(),
                last_error=None,
            )
        except Exception as erro:
            repositorio.finalizar_entrega(
                delivery_id,
                claim_token,
                "failed",
                type(erro).__name__,
            )
            self._runtime(
                "running",
                current_lead_id=None,
                last_error=type(erro).__name__,
            )

    def _verificar_controle(self) -> None:
        agora = time.monotonic()
        if agora < self.proxima_consulta_controle:
            return
        try:
            controle = repositorio.ler_comando(self.bot_id) or {}
        except bot_repository.ErroPersistencia as erro:
            self.falhas_controle += 1
            self.proxima_consulta_controle = agora + 10
            self.log.warning(
                "Não foi possível ler o comando (%s/%s): %s",
                self.falhas_controle,
                MAX_FALHAS_CONTROLE,
                erro,
            )
            if self.falhas_controle >= MAX_FALHAS_CONTROLE:
                # Sem conseguir ler um pedido de parada, o agente não pode
                # continuar enviando por conta própria.
                self.log.error(
                    "Encerrando: o comando do agente não pode ser consultado."
                )
                raise ParadaMensageiro() from erro
            return
        self.falhas_controle = 0
        self.proxima_consulta_controle = agora + 10
        destino = str(controle.get("target_runner_id") or "")
        if destino and destino != self.runner_id:
            raise ParadaMensageiro()
        comando = str(controle.get("command", "")).casefold()
        if comando == "parado":
            raise ParadaMensageiro()
        while comando == "pausado":
            self._runtime_periodico("paused")
            time.sleep(5)
            controle = repositorio.ler_comando(self.bot_id) or {}
            destino = str(controle.get("target_runner_id") or "")
            if destino and destino != self.runner_id:
                raise ParadaMensageiro()
            comando = str(controle.get("command", "")).casefold()
            if comando == "parado":
                raise ParadaMensageiro()

    def _verificar_sessao(self) -> None:
        if time.monotonic() < self.proximo_status_sessao:
            return
        estado = self.gateway.status(self.session_id)
        self._sincronizar_sessao(estado, forcar=True)
        self.proximo_status_sessao = time.monotonic() + 60
        if estado.get("status") != "ready":
            self.gateway.conectar(self.session_id)
            self._aguardar_conexao()

    def _sincronizar_sessao(
        self, estado: dict[str, Any], forcar: bool = False
    ) -> None:
        assinatura = (
            estado.get("status"),
            estado.get("qr_generated_at"),
            estado.get("connected_number"),
            estado.get("last_error"),
        )
        if not forcar and assinatura == self.ultimo_estado_sessao:
            return
        try:
            repositorio.atualizar_sessao(
                self.session_id,
                {
                    "status": estado.get("status", "error"),
                    "runner_id": self.runner_id,
                    "connected_number": estado.get("connected_number"),
                    "qr_code_data_url": estado.get("qr_code_data_url"),
                    "qr_generated_at": estado.get("qr_generated_at"),
                    "last_error": estado.get("last_error"),
                    "last_seen_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        except bot_repository.ErroPersistencia as erro:
            # Banco lento não pode encerrar o agente: a próxima volta tenta
            # gravar o estado de novo.
            self.log.warning("Estado da sessão não registrado: %s", erro)
            return
        self.ultimo_estado_sessao = assinatura

    def _runtime_periodico(self, status: str, **dados: Any) -> None:
        if time.monotonic() >= self.proximo_heartbeat:
            self._runtime(status, **dados)

    def _runtime(self, status: str, **dados: Any) -> None:
        try:
            repositorio.atualizar_runtime(
                self.bot_id,
                {
                    "runner_id": self.runner_id,
                    "status": status,
                    "heartbeat_at": datetime.now(timezone.utc).isoformat(),
                    **dados,
                },
            )
        except bot_repository.ErroPersistencia as erro:
            # Só informa o andamento na tela: tentar de novo na próxima volta
            # é melhor do que parar um agente que está trabalhando.
            self.log.warning("Andamento não registrado: %s", erro)
        self.proximo_heartbeat = time.monotonic() + 60

    def _esperar(self, segundos: float) -> None:
        fim = time.monotonic() + max(0, segundos)
        while time.monotonic() < fim:
            self._verificar_controle()
            time.sleep(max(0, min(1, fim - time.monotonic())))


def dentro_da_agenda(agenda: dict[str, Any], agora: datetime) -> bool:
    dia = agenda.get(DIAS[agora.weekday()])
    if not isinstance(dia, dict) or not dia.get("enabled"):
        return False
    inicio = _minutos(str(dia.get("start", "")))
    fim = _minutos(str(dia.get("end", "")))
    atual = agora.hour * 60 + agora.minute
    return inicio is not None and fim is not None and inicio <= atual < fim


def _minutos(valor: str) -> int | None:
    try:
        hora, minuto = (int(parte) for parte in valor.split(":", 1))
    except (TypeError, ValueError):
        return None
    if not 0 <= hora <= 23 or not 0 <= minuto <= 59:
        return None
    return hora * 60 + minuto


def _mensagem_erro(erro: Exception) -> str:
    """Preserva o diagnóstico sem gravar uma mensagem excessivamente longa."""
    mensagem = str(erro).strip() or type(erro).__name__
    return mensagem[:500]


class SiteModeloAusente(RuntimeError):
    """A mensagem pede o site modelo e este lead ainda não tem o link."""


def renderizar_mensagem(modelo: str, lead: dict[str, Any]) -> str:
    site = str(lead.get("model_site_url") or "").strip()
    if "{site_modelo}" in modelo and not site:
        raise SiteModeloAusente(
            "O lead não tem site modelo para incluir na mensagem."
        )
    valores = {
        "nome": str(lead.get("name") or ""),
        "empresa": str(lead.get("company") or ""),
        "nicho": str(lead.get("niche") or ""),
        "site_modelo": site,
    }
    mensagem = modelo
    for chave, valor in valores.items():
        mensagem = mensagem.replace(f"{{{chave}}}", valor)
    return mensagem.strip()


def executar_mensageiro(slug: str) -> None:
    try:
        MensageiroWhatsApp(slug).executar()
    except bot_repository.ErroPersistencia:
        logging.getLogger("mensageiro_whatsapp").exception(
            "Supabase indisponível para o agente de WhatsApp."
        )
        raise
