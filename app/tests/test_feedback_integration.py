"""Opt-in checks against disposable PostgreSQL, Redis and a running chat-svc.

Set FEEDBACK_INTEGRATION=1 only in an isolated test deployment with the production
schema. POSTGRES_URL, REDIS_URL and USER_CONTEXT_KEY_FILE must match chat-svc.
Fixtures are retained for inspection. No existing records are changed.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import time
import uuid

import pytest

pytestmark = pytest.mark.skipif(os.getenv('FEEDBACK_INTEGRATION') != '1', reason='requires isolated services')


def test_feedback_websocket_postgres_redis():
    asyncio.run(run_scenarios())


async def run_scenarios():
    import asyncpg
    from websockets.asyncio.client import connect
    from app import user_context
    from app.db.session import redis_client
    from app.services.redis_cache import profile_key, recent_messages_key

    db = await asyncpg.connect(os.environ['POSTGRES_URL'].replace('postgresql+asyncpg:', 'postgresql:'))
    user_id, other_id, session_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    messages = [uuid.uuid4() for _ in range(30)]
    user_message, foreign_message = uuid.uuid4(), uuid.uuid4()
    await db.executemany('INSERT INTO auth.users(id,email,password_hash) VALUES($1,$2,$3)', [
        (uid, f'ivhr106-{uid}@example.invalid', 'disabled-test-account') for uid in (user_id, other_id)])
    await db.execute('INSERT INTO chat.chat_sessions(id,user_id) VALUES($1,$2)', session_id, user_id)
    await db.executemany('''INSERT INTO chat.chat_messages(id,session_id,user_id,role,content,created_at)
        VALUES($1,$2,$3,'assistant','IVHR-106 test', now() + $4 * interval '1 second')''',
        [(mid, session_id, user_id, index) for index, mid in enumerate(messages)])
    await db.execute("INSERT INTO chat.chat_messages(id,session_id,user_id,role,content) VALUES($1,$2,$3,'user','test')", user_message, session_id, user_id)
    await db.execute("INSERT INTO chat.chat_messages(id,session_id,user_id,role,content) VALUES($1,$2,$3,'assistant','test')", foreign_message, session_id, other_id)
    await redis_client.setex(profile_key(user_id), 600, '{}')

    def token():
        def encode(value):
            return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b'=').decode()
        now = int(time.time())
        data = encode({'alg': 'HS256', 'typ': 'JWT'}) + '.' + encode({
            'iss': 'auth-svc', 'aud': 'chat-svc', 'sub': str(user_id), 'role': 'student', 'iat': now, 'exp': now + 300})
        key = user_context.load_keys(os.environ['USER_CONTEXT_KEY_FILE'])[0]
        signature = base64.urlsafe_b64encode(hmac.new(key, data.encode(), hashlib.sha256).digest()).rstrip(b'=').decode()
        return data + '.' + signature

    async def request(ws, payload, expected):
        await ws.send(json.dumps(payload))
        result = json.loads(await asyncio.wait_for(ws.recv(), 5))
        assert result['type'] == expected, result
        return result

    async def feedback(ws, value, message_id=messages[-1]):
        result = await request(ws, {'type': 'feedback_set', 'message_id': str(message_id), 'helpful': value}, 'feedback_saved')
        assert result['helpful'] is value
        rows = await db.fetch('SELECT helpful FROM chat.feedback WHERE message_id=$1 AND user_id=$2', message_id, user_id)
        assert len(rows) == (0 if value is None else 1)
        if rows:
            assert rows[0]['helpful'] is value

    url = os.getenv('FEEDBACK_WS_URL', 'ws://127.0.0.1:8000/ws/chat')
    headers = {user_context.HEADER: token()}
    try:
        async with connect(url, additional_headers=headers) as ws:
            assert json.loads(await ws.recv())['type'] == 'connected'
            page = await request(ws, {'type': 'history_get', 'limit': 20}, 'history_page')
            assert page['source'] == 'postgres'
            assert all(item['helpful'] is None for item in page['items'])
            for value in (True, True, False, False, None, None, True):
                await feedback(ws, value)
                page = await request(ws, {'type': 'history_get', 'limit': 3}, 'history_page')
                assert page['source'] == 'redis'
                assert [item['id'] for item in page['items']] == [str(mid) for mid in messages[-3:]]
                assert page['items'][-1]['helpful'] is value
            page = await request(ws, {'type': 'history_get', 'limit': 50}, 'history_page')
            assert page['source'] == 'postgres' and len(page['items']) == 32
            assert page['items'][-1]['helpful'] is True
            await feedback(ws, False, messages[-2])
            page = await request(ws, {'type': 'history_get', 'limit': 3, 'before_message_id': str(messages[-1])}, 'history_page')
            assert page['source'] == 'postgres'
            assert [item['id'] for item in page['items']] == [str(mid) for mid in messages[-4:-1]]
            assert page['items'][-1]['helpful'] is False
            for bad in (-1, 0, 1, 5, 'true', 'false', [], {}):
                await request(ws, {'type': 'feedback_set', 'message_id': str(messages[-1]), 'helpful': bad}, 'error')
                await request(ws, {'type': 'ping'}, 'pong')
            for mid in (foreign_message, user_message, uuid.uuid4()):
                for value in (True, None):
                    await request(ws, {'type': 'feedback_set', 'message_id': str(mid), 'helpful': value}, 'error')
            await request(ws, {'type': 'feedback_set', 'message_id': str(messages[-1])}, 'error')
            await request(ws, {'type': 'feedback_set', 'message_id': 'bad', 'helpful': True}, 'error')
            await request(ws, {'type': 'ping'}, 'pong')
            function_name = 'feedback_failure_' + uuid.uuid4().hex
            await db.execute(f"""CREATE FUNCTION chat.{function_name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'IVHR-106 injected failure'; END $$""")
            await db.execute(f'CREATE TRIGGER {function_name} BEFORE INSERT ON chat.feedback FOR EACH ROW EXECUTE FUNCTION chat.{function_name}()')
            try:
                await request(ws, {'type': 'feedback_set', 'message_id': str(messages[-1]), 'helpful': False}, 'error')
                await request(ws, {'type': 'ping'}, 'pong')
                assert await db.fetchval('SELECT helpful FROM chat.feedback WHERE message_id=$1', messages[-1]) is True
            finally:
                await db.execute(f'DROP TRIGGER {function_name} ON chat.feedback')
                await db.execute(f'DROP FUNCTION chat.{function_name}()')
            await feedback(ws, True)

        async with connect(url, additional_headers={user_context.HEADER: token()}) as ws:
            await ws.recv()
            page = await request(ws, {'type': 'history_get', 'limit': 3}, 'history_page')
            assert page['items'][-1]['helpful'] is True

        async def concurrent_vote(value):
            async with connect(url, additional_headers={user_context.HEADER: token()}) as ws:
                await ws.recv()
                await request(ws, {'type': 'feedback_set', 'message_id': str(messages[-1]), 'helpful': value}, 'feedback_saved')
        await asyncio.gather(*(concurrent_vote(value) for value in [True, False, None] * 6))
        assert await db.fetchval('SELECT count(*) FROM chat.feedback WHERE message_id=$1 AND user_id=$2', messages[-1], user_id) <= 1
        async with connect(url, additional_headers={user_context.HEADER: token()}) as ws:
            await ws.recv()
            await feedback(ws, None)
            page = await request(ws, {'type': 'history_get', 'limit': 3}, 'history_page')
            assert page['items'][-1]['helpful'] is None
        assert await redis_client.llen(recent_messages_key(session_id)) == 20
    finally:
        await db.close()
        await redis_client.aclose()
