import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.services import redis_cache
from app.services.history_service import HistoryService
from app.ws.schemas import WsFeedbackSet


@pytest.mark.parametrize('value', [True, False, None])
def test_feedback_accepts_only_binary_or_removed(value):
    request = WsFeedbackSet(type='feedback_set', message_id=uuid.uuid4(), helpful=value)
    assert request.helpful is value


@pytest.mark.parametrize('value', [-1, 0, 1, 5, 'true', 'false', '1', '', [], {}])
def test_feedback_rejects_coercion(value):
    with pytest.raises(ValidationError):
        WsFeedbackSet(type='feedback_set', message_id=uuid.uuid4(), helpful=value)


def test_missing_feedback_is_not_removal():
    with pytest.raises(ValidationError):
        WsFeedbackSet(type='feedback_set', message_id=uuid.uuid4())


def test_recent_cache_reads_tail(monkeypatch):
    client = SimpleNamespace(lrange=AsyncMock(return_value=[]))
    monkeypatch.setattr(redis_cache, 'redis_client', client)
    session_id = uuid.uuid4()
    asyncio.run(redis_cache.RedisCacheService().get_recent_messages(session_id, 3))
    client.lrange.assert_awaited_once_with(redis_cache.recent_messages_key(session_id), -3, -1)


def test_feedback_overlay_preserves_false_and_ignores_stale_cache():
    message_id = uuid.uuid4()
    items = [{'id': str(message_id), 'role': 'assistant', 'helpful': True}]
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [(message_id, False)])))
    service = HistoryService(None)
    result = asyncio.run(service._with_feedback(db, items, uuid.uuid4()))
    assert result[0]['helpful'] is False
    assert items[0]['helpful'] is True
    db.execute.return_value = SimpleNamespace(all=lambda: [])
    assert asyncio.run(service._with_feedback(db, items, uuid.uuid4()))[0]['helpful'] is None


@pytest.mark.parametrize('error', [ValueError('unavailable'), SQLAlchemyError('test database failure')])
def test_feedback_failure_keeps_websocket_alive(monkeypatch, error):
    from contextlib import asynccontextmanager
    from fastapi import WebSocketDisconnect
    from app.ws import handler as module

    @asynccontextmanager
    async def session():
        yield object()

    handler = module.ChatWebSocketHandler()
    handler.cache = SimpleNamespace(get_profile=AsyncMock(return_value={}),
                                    register_connection=AsyncMock(), unregister_connection=AsyncMock())
    handler.session_service = SimpleNamespace(get_or_create_session_id=AsyncMock(return_value=uuid.uuid4()))
    handler.feedback_service = SimpleNamespace(save_feedback=AsyncMock(side_effect=error))
    monkeypatch.setattr(handler, '_extract_user_id', lambda *_: uuid.uuid4())
    monkeypatch.setattr(module, 'SessionLocal', session)
    monkeypatch.setattr(module.manager, 'connect', AsyncMock())
    monkeypatch.setattr(module.manager, 'disconnect', lambda *_: None)
    socket = SimpleNamespace(send_json=AsyncMock(), receive_json=AsyncMock(side_effect=[
        {'type': 'feedback_set', 'message_id': str(uuid.uuid4()), 'helpful': True},
        {'type': 'ping'}, WebSocketDisconnect(),
    ]))
    asyncio.run(handler.handle(socket))
    assert [call.args[0]['type'] for call in socket.send_json.call_args_list] == ['connected', 'error', 'pong']
