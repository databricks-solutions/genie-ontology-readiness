"""Phase-2 SDK reads preserve identity, fallback, deadlines and caches offline."""
import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from databricks.sdk.service.dashboards import GenieSpace
from databricks.sdk.service.iam import User, ComplexValue
from databricks.sdk.service.serving import ServingEndpoint

from server import config, sdk_client, security
from server.routes import _shared, genie


@pytest.fixture(autouse=True)
def clean_state():
    _shared._cache_clear()
    security._identity_cache.clear()
    config.set_user_token(None)
    yield
    config.set_user_token(None)
    _shared._cache_clear()
    security._identity_cache.clear()


@pytest.mark.parametrize('site', ['genie', 'models'])
@pytest.mark.parametrize('token,force_sp,expected', [
    ('viewer', False, 'viewer'), (None, False, 'sp'), ('viewer', True, 'sp'),
])
def test_list_identity_and_worker_materialization(site, token, force_sp, expected):
    main_thread = threading.get_ident()
    client = MagicMock()

    def rows():
        # Generator body executes only when consumed, not when created.
        assert threading.get_ident() != main_thread
        assert config.get_user_token() == (token if not force_sp else None)
        if site == 'genie':
            yield GenieSpace(space_id='agent', title='Agent')
        else:
            yield ServingEndpoint(name='chat-model', task='llm/v1/chat')
            yield ServingEndpoint(name='embedding', task='llm/v1/embeddings')

    client.genie.list_spaces.side_effect = rows
    client.serving_endpoints.list.side_effect = rows

    def build(identity):
        assert threading.get_ident() != main_thread
        assert identity == expected
        return client

    async def run():
        config.set_user_token(token)
        if site == 'genie':
            result = await genie.list_genie_agents('principal', token)
            assert result == {'spaces': [{'id': 'agent', 'title': 'Agent'}]}
        else:
            result = await _shared.list_available_models()
            assert [r['id'] for r in result] == ['chat-model']
            assert await _shared.list_available_models() == result
            assert client.serving_endpoints.list.call_count == 1

    with patch.object(config, 'FORCE_SP', force_sp), \
         patch.object(sdk_client, '_pat_client', side_effect=build) as pat, \
         patch.object(sdk_client, '_sp_client', side_effect=lambda: build('sp')) as sp:
        asyncio.run(run())
        assert pat.call_count == (expected == 'viewer')
        assert sp.call_count == (expected == 'sp')


@pytest.mark.parametrize('site', ['genie', 'models'])
@pytest.mark.parametrize('during_build', [False, True])
def test_list_failure_has_no_sp_retry(site, during_build):
    client = MagicMock()

    def broken():
        yield from ()
        raise RuntimeError('denied')

    client.genie.list_spaces.side_effect = broken
    client.serving_endpoints.list.side_effect = broken

    async def run():
        config.set_user_token('viewer')
        if site == 'genie':
            result = await genie.list_genie_agents('principal', 'viewer')
            assert result['spaces'] == [] and result['note']
        else:
            result = await _shared.list_available_models()
            assert {r['id'] for r in result} == set(_shared.AI_MODELS)
            assert await _shared.list_available_models() == result

    with patch.object(sdk_client, '_pat_client', side_effect=RuntimeError('build') if during_build else None,
                      return_value=client) as pat, patch.object(sdk_client, '_sp_client') as sp:
        asyncio.run(run())
        assert pat.call_count == 1
        sp.assert_not_called()


def test_models_empty_and_ten_minute_cache():
    client = MagicMock()
    client.serving_endpoints.list.return_value = []

    async def run():
        with patch.object(sdk_client, 'workspace_client', AsyncMock(return_value=client)) as factory:
            with patch.object(_shared.time, 'time', return_value=1000):
                result = await _shared.list_available_models()
            assert {r['id'] for r in result} == set(_shared.AI_MODELS)
            with patch.object(_shared.time, 'time', return_value=1599):
                assert await _shared.list_available_models() == result
            assert factory.await_count == 1
            with patch.object(_shared.time, 'time', return_value=1600):
                await _shared.list_available_models()
            assert factory.await_count == 2
    asyncio.run(run())


@pytest.mark.parametrize('force_sp', [False, True])
def test_explicit_identity_token_and_positive_cache(force_sp):
    main_thread = threading.get_ident()
    seen = []

    def pat(token):
        assert threading.get_ident() != main_thread
        seen.append(token)

        def me():
            assert threading.get_ident() != main_thread
            return User(user_name=f' {token}@EXAMPLE.COM ')
        return SimpleNamespace(current_user=SimpleNamespace(me=me))

    async def run():
        config.set_user_token('ambient')
        with patch.object(security.time, 'time', return_value=1000):
            assert await security._identity_from_token('first') == 'first@example.com'
            assert await security._identity_from_token('second') == 'second@example.com'
        with patch.object(security.time, 'time', return_value=1599):
            assert await security._identity_from_token('first') == 'first@example.com'
        assert seen == ['first', 'second']
        with patch.object(security.time, 'time', return_value=1600):
            await security._identity_from_token('first')
        assert seen == ['first', 'second', 'first']

    with patch.object(config, 'FORCE_SP', force_sp), \
         patch.object(sdk_client, '_pat_client', side_effect=pat), \
         patch.object(sdk_client, '_sp_client') as sp:
        asyncio.run(run())
        sp.assert_not_called()


@pytest.mark.parametrize('outcome', ['error', 'empty', 'email'])
def test_identity_degradation_and_negative_cache(outcome):
    client = MagicMock()
    client.current_user.me.return_value = User(emails=[ComplexValue(value=' PRIMARY@EXAMPLE.COM ', primary=True)]) \
        if outcome == 'email' else User()
    if outcome == 'error':
        client.current_user.me.side_effect = RuntimeError('denied')

    async def run():
        with patch.object(security, 'workspace_client_for_token', AsyncMock(return_value=client)) as factory:
            with patch.object(security.time, 'time', return_value=1000):
                result = await security.resolve_principal(' Header@Example.com ', 'token')
            assert result == ('primary@example.com' if outcome == 'email' else 'header@example.com')
            with patch.object(security.time, 'time', return_value=1059):
                await security._identity_from_token('token')
            assert factory.await_count == 1
            with patch.object(security.time, 'time', return_value=1060):
                await security._identity_from_token('token')
            assert factory.await_count == (1 if outcome == 'email' else 2)
    asyncio.run(run())


@pytest.mark.parametrize('stage', ['build', 'read'])
def test_identity_five_second_hard_deadline(stage):
    async def run():
        release = threading.Event()
        client = MagicMock()
        if stage == 'read':
            client.current_user.me.side_effect = lambda: release.wait(1)

        async def factory(token):
            if stage == 'build':
                await asyncio.Event().wait()
            return client

        original_wait_for = asyncio.wait_for
        deadlines = []

        async def short_wait(awaitable, timeout):
            deadlines.append(timeout)
            return await original_wait_for(awaitable, timeout=0.02)

        try:
            with patch.object(security, 'workspace_client_for_token', factory), \
                 patch.object(security.asyncio, 'wait_for', short_wait):
                start = time.monotonic()
                assert await security.resolve_principal('header@example.com', 'token') == 'header@example.com'
                assert time.monotonic() - start < 0.5
                assert deadlines == [5]
                assert security._identity_cache[security._token_fingerprint('token')][1] is None
        finally:
            release.set()
    asyncio.run(run())


def test_explicit_token_factory_keeps_product_tags():
    from server.user_agent import PRODUCT_VERSION, product_name

    with patch.object(sdk_client, 'get_workspace_host', return_value='https://workspace.example'), \
         patch.object(sdk_client, 'Config') as cfg, \
         patch.object(sdk_client, 'WorkspaceClient') as constructor:
        result = asyncio.run(sdk_client.workspace_client_for_token('specific-token'))
        assert result is constructor.return_value
        assert cfg.call_args.kwargs['token'] == 'specific-token'
        assert cfg.call_args.kwargs['auth_type'] == 'pat'
        assert cfg.call_args.kwargs['product'] == product_name()
        assert cfg.call_args.kwargs['product_version'] == PRODUCT_VERSION
