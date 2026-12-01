"""Conexão com o Supabase: login que falha não pode ficar guardado."""

from __future__ import annotations

import base64
import json
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import bot_repository


def _token_valido(segundos: int) -> str:
    """Monta um acesso com validade conhecida, no formato do Supabase."""
    corpo = json.dumps({"sub": "abc", "exp": int(time.time()) + segundos})
    partes = [
        base64.urlsafe_b64encode(valor).decode("ascii").rstrip("=")
        for valor in (b'{"alg":"HS256"}', corpo.encode("utf-8"), b"assinatura")
    ]
    return ".".join(partes)


class ClienteFake:
    def __init__(self, renovar, usuario=None) -> None:
        self.sessao_aplicada: tuple[str, str] | None = None

        def set_session(acesso, atualizacao):
            self.sessao_aplicada = (acesso, atualizacao)

        self.auth = SimpleNamespace(
            refresh_session=renovar,
            set_session=set_session,
            get_user=lambda: SimpleNamespace(user=usuario),
            on_auth_state_change=lambda *_args: None,
        )


class ObterClienteTest(unittest.TestCase):
    def setUp(self) -> None:
        bot_repository.descartar_cliente()
        self.sessao = {
            "supabase_url": "https://exemplo.supabase.co",
            "publishable_key": "sb_publishable_teste",
            "refresh_token": "refresh-123",
            "access_token": "access-123",
        }

    def tearDown(self) -> None:
        bot_repository.descartar_cliente()

    def _supabase(self, renovar, usuario=None):
        self.cliente = ClienteFake(renovar, usuario)
        modulo = SimpleNamespace(create_client=lambda *_args: self.cliente)
        return mock.patch.dict("sys.modules", {"supabase": modulo})

    def test_falha_na_renovacao_nao_guarda_cliente(self) -> None:
        def renovar(_token):
            raise RuntimeError("refresh token já utilizado")

        with mock.patch.object(
            bot_repository, "carregar_sessao", return_value=self.sessao
        ), self._supabase(renovar):
            with self.assertRaises(bot_repository.ErroPersistencia):
                bot_repository.obter_cliente()
        self.assertIsNone(bot_repository.cliente_autenticado())

    def test_usa_o_acesso_salvo_quando_a_web_renovou_antes(self) -> None:
        # O painel renovou primeiro e invalidou o código guardado aqui;
        # o acesso em disco continua válido e precisa ser aproveitado.
        def renovar(_token):
            raise RuntimeError("Invalid Refresh Token: Already Used")

        with mock.patch.object(
            bot_repository, "carregar_sessao", return_value=self.sessao
        ), self._supabase(renovar, usuario={"id": "abc"}):
            self.assertIsNotNone(bot_repository.obter_cliente())
        self.assertEqual(
            self.cliente.sessao_aplicada, ("access-123", "refresh-123")
        )

    def test_nova_tentativa_conecta_depois_da_falha(self) -> None:
        tentativas = {"total": 0}

        def renovar(_token):
            tentativas["total"] += 1
            if tentativas["total"] == 1:
                raise RuntimeError("refresh token já utilizado")
            return SimpleNamespace(
                session=SimpleNamespace(
                    access_token="novo-access", refresh_token="novo-refresh"
                )
            )

        with mock.patch.object(
            bot_repository, "carregar_sessao", return_value=self.sessao
        ), mock.patch.object(
            bot_repository, "salvar_sessao"
        ), self._supabase(renovar):
            with self.assertRaises(bot_repository.ErroPersistencia):
                bot_repository.obter_cliente()
            self.assertIsNotNone(bot_repository.obter_cliente())
        self.assertEqual(tentativas["total"], 2)

    def test_acesso_valido_nao_renova_e_preserva_a_sessao_do_painel(self) -> None:
        # Renovar sem necessidade invalidaria o código do painel e derrubaria
        # o login dos dois lados.
        chamadas = {"total": 0}

        def renovar(_token):
            chamadas["total"] += 1
            raise AssertionError("não deveria renovar com acesso válido")

        sessao = {**self.sessao, "access_token": _token_valido(3600)}
        with mock.patch.object(
            bot_repository, "carregar_sessao", return_value=sessao
        ), self._supabase(renovar):
            self.assertIsNotNone(bot_repository.obter_cliente())
        self.assertEqual(chamadas["total"], 0)
        self.assertEqual(
            self.cliente.sessao_aplicada,
            (sessao["access_token"], "refresh-123"),
        )

    def test_acesso_perto_de_vencer_e_renovado(self) -> None:
        def renovar(_token):
            return SimpleNamespace(
                session=SimpleNamespace(
                    access_token="novo-access", refresh_token="novo-refresh"
                )
            )

        sessao = {**self.sessao, "access_token": _token_valido(60)}
        with mock.patch.object(
            bot_repository, "carregar_sessao", return_value=sessao
        ), mock.patch.object(bot_repository, "salvar_sessao"), self._supabase(renovar):
            self.assertIsNotNone(bot_repository.obter_cliente())
        self.assertEqual(
            self.cliente.sessao_aplicada, ("novo-access", "novo-refresh")
        )

    def test_erro_401_descarta_o_cliente(self) -> None:
        bot_repository._cliente = object()

        def chamada():
            raise RuntimeError("{'code': 401, 'message': 'Invalid JWT'}")

        with self.assertRaises(bot_repository.ErroPersistencia):
            bot_repository._executar("registrar o executor", chamada)
        self.assertIsNone(bot_repository.cliente_autenticado())


if __name__ == "__main__":
    unittest.main()
