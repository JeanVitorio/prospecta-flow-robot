"""Testes do gate de transporte no executor remoto."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from runner_remoto import RunnerRemoto


class RunnerRemotoTest(unittest.TestCase):
    def _runner(self, gateway_ativo: bool = False) -> RunnerRemoto:
        runner = RunnerRemoto.__new__(RunnerRemoto)
        runner.runner_id = "runner-1"
        runner.gateway_ativo = gateway_ativo
        runner.processos = MagicMock()
        runner.gateway = MagicMock()
        runner.gateway.processo_vivo.return_value = gateway_ativo
        runner.gateway.esta_saudavel.return_value = gateway_ativo
        runner.gateway.iniciar.return_value = gateway_ativo
        runner.processos.possui_ativos.return_value = False
        runner._falhas_gateway = 0
        runner._requisicoes_confirmadas = set()
        return runner

    @patch("runner_remoto.message_repository.confirmar_comando")
    @patch("runner_remoto.message_repository.carregar_config")
    @patch("runner_remoto.message_repository.listar_comandos_runner")
    def test_provider_meta_removido_e_ignorado(
        self,
        listar: MagicMock,
        carregar: MagicMock,
        confirmar: MagicMock,
    ) -> None:
        listar.return_value = [
            {
                "bot_id": "bot-meta",
                "request_id": "req-meta",
                "command": "rodando",
            }
        ]
        carregar.return_value = {
            "slug": "campanha-meta",
            "provider": "meta_cloud_api",
        }
        runner = self._runner()

        runner._processar_comandos_mensagens()

        runner.processos.iniciar_mensagens.assert_not_called()
        confirmar.assert_called_once_with("bot-meta", "req-meta")

    @patch("runner_remoto.message_repository.atualizar_sessao")
    @patch("runner_remoto.message_repository.confirmar_comando")
    @patch("runner_remoto.message_repository.carregar_config")
    @patch("runner_remoto.message_repository.listar_comandos_runner")
    def test_web_continua_exigindo_gateway(
        self,
        listar: MagicMock,
        carregar: MagicMock,
        confirmar: MagicMock,
        atualizar_sessao: MagicMock,
    ) -> None:
        listar.return_value = [
            {
                "bot_id": "bot-web",
                "request_id": "req-web",
                "command": "rodando",
            }
        ]
        carregar.return_value = {
            "slug": "campanha-web",
            "provider": "whatsapp_web",
            "whatsapp_session_id": "sessao-web",
        }
        runner = self._runner()

        runner._processar_comandos_mensagens()

        runner.processos.iniciar_mensagens.assert_not_called()
        confirmar.assert_not_called()
        # Sem o serviço, a tela precisa dizer o motivo em vez de esperar o QR.
        destino, dados = atualizar_sessao.call_args.args
        self.assertEqual(destino, "sessao-web")
        self.assertEqual(dados["status"], "error")
        self.assertIn("serviço de WhatsApp", dados["last_error"])

    @patch("runner_remoto.message_repository.atualizar_sessao")
    @patch("runner_remoto.message_repository.confirmar_comando")
    @patch("runner_remoto.message_repository.carregar_config")
    @patch("runner_remoto.message_repository.listar_comandos_runner")
    def test_web_com_gateway_inicia_e_confirma(
        self,
        listar: MagicMock,
        carregar: MagicMock,
        confirmar: MagicMock,
        atualizar_sessao: MagicMock,
    ) -> None:
        listar.return_value = [
            {
                "bot_id": "bot-web",
                "request_id": "req-web",
                "command": "rodando",
            }
        ]
        carregar.return_value = {
            "slug": "campanha-web",
            "provider": "whatsapp_web",
            "whatsapp_session_id": "sessao-web",
        }
        runner = self._runner(gateway_ativo=True)

        runner._processar_comandos_mensagens()

        runner.processos.iniciar_mensagens.assert_called_once_with("campanha-web")
        confirmar.assert_called_once_with("bot-web", "req-web")
        self.assertEqual(
            atualizar_sessao.call_args.args[1]["status"], "connecting"
        )

    @patch("runner_remoto.message_repository.atualizar_sessao")
    @patch("runner_remoto.message_repository.confirmar_comando")
    @patch("runner_remoto.message_repository.carregar_config")
    @patch("runner_remoto.message_repository.listar_comandos_runner")
    def test_gateway_caido_e_religado_antes_de_iniciar(
        self,
        listar: MagicMock,
        carregar: MagicMock,
        confirmar: MagicMock,
        _atualizar_sessao: MagicMock,
    ) -> None:
        listar.return_value = [
            {
                "bot_id": "bot-web",
                "request_id": "req-web",
                "command": "rodando",
            }
        ]
        carregar.return_value = {
            "slug": "campanha-web",
            "provider": "whatsapp_web",
            "whatsapp_session_id": "sessao-web",
        }
        runner = self._runner(gateway_ativo=True)
        # O processo do serviço morreu depois da abertura do aplicativo.
        runner.gateway.processo_vivo.return_value = False
        runner.gateway.iniciar.return_value = True

        runner._processar_comandos_mensagens()

        runner.gateway.iniciar.assert_called_once_with()
        runner.processos.iniciar_mensagens.assert_called_once_with("campanha-web")
        confirmar.assert_called_once_with("bot-web", "req-web")

    def test_servico_lento_nao_e_reiniciado_durante_a_conexao(self) -> None:
        runner = self._runner(gateway_ativo=True)
        # O serviço está vivo, só demorando: abrir o QR Code ocupa ele.
        runner.gateway.esta_saudavel.return_value = False

        for _ in range(3):
            runner._garantir_gateway()

        runner.gateway.parar.assert_not_called()
        runner.gateway.iniciar.assert_not_called()

    def test_servico_mudo_por_muito_tempo_e_reaberto(self) -> None:
        runner = self._runner(gateway_ativo=True)
        runner.gateway.esta_saudavel.return_value = False

        for _ in range(8):
            runner._garantir_gateway()

        runner.gateway.iniciar.assert_called_once_with()

    def test_agente_em_uso_impede_o_reinicio_do_servico(self) -> None:
        runner = self._runner(gateway_ativo=True)
        runner.gateway.esta_saudavel.return_value = False
        runner.processos.possui_ativos.return_value = True

        for _ in range(12):
            runner._garantir_gateway()

        runner.gateway.iniciar.assert_not_called()


if __name__ == "__main__":
    unittest.main()
