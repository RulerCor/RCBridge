"""Exercise the packaged service with fake loopback WeRC + AstrBot; never loads a user profile."""
import base64, json, os, queue, socket, subprocess, sys, tempfile, threading, time, uuid
from contextlib import contextmanager
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
from websockets.sync.server import serve
from test_werc import GIF_B64, GIF_BYTES, _wxid_to_int, bridge_state, quoted, row


def run(bundle):
    key=uuid.uuid4().hex; result=queue.Queue(); connected=threading.Event(); sent=[]
    allow_inbound = threading.Event(); later = threading.Event(); finished = threading.Event()
    receive_images = threading.Event(); group_turns = threading.Event(); rich_turns = threading.Event(); image_calls = []
    native_pages = []
    png_b64 = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN0kAAAAASUVORK5CYII='
    image_errors = {
        12: (422, 'RECEIVED_MEDIA_INVALID', False),
        13: (429, 'RECEIVED_MEDIA_BUSY', False),
        14: (503, 'NATIVE_DISCONNECTED', False),
        15: (422, 'OTHER_INVALID', True),  # 422 still must not repeat
    }
    history = [row('known-private', position=2), row('sample@chatroom', type_=43, position=7)]
    originals = {pos: row(peer, position=pos) for pos, peer in
                 [(3, 'sample@chatroom'), (6, 'sample@chatroom'), (8, 'friend'), (9, 'other@chatroom'),
                  (10, 'friend'), (11, 'friend')]}
    originals[7] = history[-1]
    originals[5] = row('sample@chatroom', type_=49, position=5, server_id='18446744073709551614')
    originals[5]['card'] = {'kind': 'app_share', 'title': '视频分享', 'url': 'https://bili2233.cn/example'}
    originals[5]['payload']['message']['metadata'] = '<appmsg><type>4</type></appmsg>'
    history[1:1] = [originals[5], originals[6]]
    assert originals[8]['payload']['message']['text'] == originals[11]['payload']['message']['text']
    originals.update({pos: row('friend', type_=3, position=pos) for pos in range(12, 17)})
    originals[17] = row('friend', position=17)
    originals[17]['payload']['message']['text'] = 'image batch marker'
    originals[18] = row('gh_sample', position=18)
    originals.update({pos: row('other@chatroom', position=pos) for pos in range(19, 26)})
    for pos, member in [(19, 'friend'), (20, 'other_member')]:
        originals[pos]['author'] = {'id': member, 'source': 'wechat_message_database'}
    for pos in (19, 20):
        originals[pos]['payload']['message']['text'] = 'wxid_sample:\n@Mon3tr\u2005same question'
    originals[21]['payload']['message']['text'] = 'later context only'
    originals[22]['payload']['route'].update(sender='me', receiver='other@chatroom')
    originals[22]['payload']['message']['text'] = 'previous bot answer'

    def native_reply(pos, reference, title):
        target = originals[reference]['payload']['message']['native_message_id'] if reference else '999'
        originals[pos]['app_subtype'] = 57
        msg = originals[pos]['payload']['message']
        msg.update(text='', message_type=49, metadata=(
            f'<msg><appmsg><type>57</type><title>{title}</title><refermsg><type>1</type>'
            f'<svrid>{target}</svrid><content>quoted context</content></refermsg></appmsg></msg>'
        ))

    native_reply(23, 22, 'follow up question')
    originals[23]['payload']['message']['native_message_id'] = '18446744073709551612'
    originals[23]['card'] = {'kind': 'quote', 'text': 'follow up question'}
    originals[23]['quote'] = {'reply_text': 'follow up question', 'target': {
        'conversation': 'other@chatroom', 'server_id': originals[22]['payload']['message']['native_message_id'],
        'message_type': 1, 'text': 'previous bot answer'}}
    native_reply(24, None, 'question with an unknown reference')
    originals[25]['payload']['message']['text'] = '@Mon3tr\u2005/reset'
    share_url = 'https://example.test/article/@Mon3tr?a=1&b=%2F#section'
    app_url = 'https://example.test/play?v=1&lang=zh'
    share_cards = [
        (26, 'other@chatroom', {'kind': 'link', 'title': '网页分享', 'url': share_url}),
        (27, 'friend', {'kind': 'app_share', 'title': '邀请阅读 <说明>', 'url': app_url}),
        (28, 'gh_sample', {'kind': 'app_share', 'title': '[图片]', 'url': None}),
    ]
    for pos, peer, card in share_cards:
        originals[pos] = row(peer, type_=49, position=pos)
        originals[pos]['card'] = dict(card, thumbnail_url='https://example.test/thumb.png')
    originals[29] = row('friend', position=29)
    originals[30] = row('friend', position=30)
    originals[29]['payload']['route'].update(sender='me', receiver='friend')
    originals[29]['payload']['message']['text'] = 'hello'  # Identical to the peer's originals.
    native_reply(30, 29, 'private answer to bot')
    originals[30]['payload']['message']['native_message_id'] = '18446744073709551613'
    originals[4] = row('friend', position=4)
    native_reply(4, None, 'private quote from previous run')
    native_reply(3, None, 'group quote from previous run')
    originals[3]['card'] = {'kind': 'quote', 'text': 'group quote from previous run'}
    history[1:1] = [originals[3], originals[4]]
    for pos, target, title in [(31, 8, 'private answer to peer'), (32, 27, 'private answer to card'),
                               (33, 16, 'private answer to image'), (34, 26, 'private cross-room miss')]:
        originals[pos] = row('friend', position=pos)
        native_reply(pos, target, title)
        originals[pos]['card'] = dict(kind='quote', text=title, author='Mon3tr', quoted_type=1,
                                      quoted_text='the same preview is not proof')
    for pos, typ in [(35, 34), (36, 43), (37, 47), (38, 49), (39, 42), (40, 48), (41, 49), (42, 10002), (43, 1), (44, 62)]:
        originals[pos] = row('enterprise@im.chatroom' if pos != 43 else 'friend', type_=typ, position=pos)
        if typ != 1:
            originals[pos]['payload']['message'].update(text='', metadata='<msg>hidden native metadata</msg>')
    originals[38]['file'] = {'name': '示例.txt', 'size_bytes': None, 'extension': 'txt'}
    originals[39]['card'] = {'kind': 'contact', 'nickname': 'Example contact', 'username': 'not-for-display'}
    originals[40]['card'] = {'kind': 'location', 'label': 'Example place', 'latitude': '1.1', 'longitude': '2.2'}
    originals[41]['card'] = {'kind': 'forward', 'title': 'Merged', 'entries': [{'author': 'Alice', 'text': 'Nested hello'}, {'video_available': True}]}
    originals[42]['card'] = {'kind': 'record', 'detail': {'kind': 'revoke', 'text': 'not-a-chat-message'}}
    originals[43]['payload']['message']['text'] = '可以发一下邀请链接吗？'
    voice_bytes = b'RIFF-synthetic-voice'
    video_bytes = b'synthetic-mp4-fixture'
    file_bytes = b'synthetic-file-fixture'
    rich_media = {'/api/v1/messages/native/35/voice': ('audio/wav', voice_bytes),
                  '/api/v1/messages/native/36/video': ('video/mp4', video_bytes),
                  '/api/v1/messages/native/37/emoticon': ('image/gif', GIF_BYTES),
                  '/api/v1/messages/native/38/file': ('application/octet-stream', file_bytes),
                  '/api/v1/messages/native/44/video': ('video/mp4', video_bytes)}
    rich_downloaded = set()
    group_response = {'account_id':'test-account', 'data':{'sample@chatroom':'Synced title','directory-only@chatroom':'Directory only'}}
    friend_response = {'account_id':'test-account','data_mode':'local_friend_directory','data':[
        {'username':'friend','nickname':'Test friend','remark':'Test remark'},
        {'username':'quiet-friend','nickname':'Quiet friend','remark':None},
        {'username':'sample@chatroom','nickname':'Not a friend','remark':None},
    ]}
    categorized = {'account_id':'test-account','data_mode':'local_categorized_directory','data':[
        {'username':'quiet-friend','nickname':'Quiet friend','remark':None,'category':'friend'},
        {'username':'startup-only@chatroom','nickname':'Auto-discovered group','remark':None,'category':'group'},
        {'username':'friend','nickname':'Test friend','remark':'Test remark','category':'friend'},
        {'username':'sample@chatroom','nickname':'Sample group','remark':None,'category':'group'},
        {'username':'gh_sample','nickname':'Sample official','remark':None,'category':'subscription'},
        {'username':'sample@openim','nickname':'Enterprise contact','remark':None,'category':'enterprise'},
    ]}
    directory_enabled = True
    class Fake(BaseHTTPRequestHandler):
        def log_message(self,*a):pass
        def reply(self,obj,status=200):
            data=json.dumps(obj).encode();self.send_response(status);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(data)
        def do_GET(self):
            assert self.headers['Authorization']=='Bearer demo'
            if self.path.startswith('/api/v1/messages/native/stream?'):
                assert self.headers['Last-Event-ID']=='7';connected.wait(4);self.send_response(200);self.send_header('Content-Type','text/event-stream');self.end_headers()
                def emit(*positions):
                    for pos in sorted(set(positions)):
                        history.append(originals[pos])
                    frame = ''.join(f'event: message.received\nid: {pos}\ndata: '+json.dumps(originals[pos])+'\n\n' for pos in positions)
                    # Flush complete frames through requests' fixed-size stream reads.
                    self.wfile.write((frame + ':' + ' '*256 + '\n\n').encode())
                    self.wfile.flush()
                assert allow_inbound.wait(10)
                emit(8, 9)
                assert later.wait(10)
                emit(10, 11)
                if receive_images.wait(12):
                    emit(12, 12, 13, 13, 14, 15, 16, 17, 18)
                if group_turns.wait(12):
                    emit(19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34)
                if rich_turns.wait(12):
                    emit(*range(35, 45))
                # Keep the stream open until after the requests, so it never replays.
                finished.wait(12)
                return
            media_path = urlsplit(self.path).path
            if media_path in rich_media:
                assert parse_qs(urlsplit(self.path).query) == {'account_id': ['test-account']}
                if not media_path.endswith('/voice') and media_path not in rich_downloaded:
                    code = 'ASSET_NOT_FOUND' if media_path.endswith('/video') else 'RECEIVED_MEDIA_NOT_FOUND'
                    self.reply({'error': {'code': code}}, 404)
                    return
                mime, body = rich_media[media_path]
                self.send_response(200)
                self.send_header('Content-Type', mime)
                if media_path.endswith('/file'):
                    self.send_header('Content-Disposition', "attachment; filename*=UTF-8''%E7%A4%BA%E4%BE%8B.txt")
                self.end_headers(); self.wfile.write(body)
                return
            if media_path == '/api/v1/messages/native/16/image':
                assert parse_qs(urlsplit(self.path).query) == {'account_id': ['test-account']}
                image_calls.append(('GET', 16))
                self.send_response(200); self.send_header('Content-Type', 'image/png'); self.end_headers()
                self.wfile.write(base64.b64decode(png_b64))
                return
            if media_path == '/api/v1/messages/native/lookup':
                q = parse_qs(urlsplit(self.path).query)
                assert q['account_id'] == ['test-account']
                if q['conversation'] != ['friend']:
                    self.reply({'error': {'code': 'NOT_FOUND', 'retryable': False}}, 404)
                    return  # Exercise the old WeRC router as well as the newer lookup.
                matches = [r for r in history if r['payload']['route']['conversation'] == 'friend'
                           and r['payload']['message']['native_message_id'] == q['server_id'][0]]
                assert len(matches) <= 1
                if matches:
                    self.reply({'data': matches[0]})
                else:
                    self.reply({'error': {'code': 'MESSAGE_NOT_IN_OBSERVATIONS'}}, 404)
            elif self.path.startswith('/api/v1/messages/native?'):
                # Discovery sees a known group while the imported contact snapshot is empty.
                query = parse_qs(urlsplit(self.path).query)
                assert query['account_id'] == ['test-account']
                after, limit = int(query['after'][0]), int(query['limit'][0])
                native_pages.append((after, limit))
                data = history[-limit:] if after == -1 else [x for x in history if x['position'] > after][:limit]
                pos = data[-1]['position'] if data else max(after, 0)
                self.reply({'data_mode':'native_observations','data':data,'next_cursor':pos})
            elif self.path.startswith('/api/v1/contacts?'):self.reply({'data':[]})
            elif self.path == '/api/v1/contacts/group-names?account_id=test-account':self.reply(group_response)
            elif self.path == '/api/v1/contacts/friends?account_id=test-account':self.reply(friend_response)
            elif self.path == '/api/v1/contacts/directory?account_id=test-account' and directory_enabled:self.reply(categorized)
            else:self.send_error(404)
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            path = urlsplit(self.path).path
            if path in rich_media:
                assert not path.endswith('/voice') and path not in rich_downloaded
                assert parse_qs(urlsplit(self.path).query) == {'account_id': ['test-account']}
                rich_downloaded.add(path)
                self.reply({'data': {'id': 'fixture'}}, 201)
                return
            if path.startswith('/api/v1/messages/native/') and path.endswith('/image'):
                pos = int(path.split('/')[-2])
                assert self.headers['Authorization'] == 'Bearer demo'
                assert parse_qs(urlsplit(self.path).query) == {'account_id': ['test-account']}
                image_calls.append(('POST', pos))
                if pos in image_errors:
                    status, code, retryable = image_errors[pos]
                    self.reply({'error': {'code': code, 'retryable': retryable, 'message': 'do not log payload'}}, status)
                else:
                    assert pos == 16
                    self.reply({'data': {'id': 'preview'}, 'sent': False})
                return
            if path == '/api/v1/media/images':
                sent.append((path, None))
                self.send_error(415)
                return
            if path == '/api/v1/media/emoticons':
                assert parse_qs(urlsplit(self.path).query) == {'account_id': ['test-account']}
                assert self.headers['Content-Type'].startswith('multipart/form-data; boundary=')
                assert b'name="file"; filename="looks-static.gif"' in raw
                sent.append((path, None))
                if b'Content-Type: image/gif\r\n\r\n' + GIF_BYTES + b'\r\n' in raw:
                    self.reply({'data': {'id': 'test-emoticon'}}, 201)
                else:
                    assert b'Content-Type: image/gif\r\n\r\nGIF89a\r\n' in raw
                    self.reply({'error': {'code': 'UNSUPPORTED_EMOTICON'}}, 415)
                return
            body = json.loads(raw)
            sent.append((path, body))
            if path == '/api/v1/messages/send-emoticon':
                assert len(self.headers['Idempotency-Key']) == 32
                assert body['account_id'] == 'test-account' and body['asset_id'] == 'test-emoticon'
                if body['username'] == 'sample@chatroom':
                    self.reply({'data': {'state': 'unknown', 'metadata': {'id': 'test-gif-unknown'}}})
                else:
                    assert body['username'] == 'known-private'
                    self.reply({'error': {'code': 'CAPABILITY_NOT_IMPLEMENTED', 'message': 'upstream detail'}}, 501)
                return
            if self.path == '/api/v1/messages/send/quote':
                m = body['message']
                original = originals[m['position']]['payload']
                assert body['account_id'] == original['account_id']
                assert m['username'] == original['target_id']
                assert m['server_id'] == original['message']['native_message_id']
                rejection = {'reject request': 'QUOTE_SOURCE_INVALID', 'card unsupported': 'QUOTE_SOURCE_TYPE_UNSUPPORTED',
                             'old WeRC': 'QUOTE_SOURCE_TYPE_UNSUPPORTED'}
                if m['text'] in rejection:
                    self.reply({'error': {'code': rejection[m['text']]}}, 422)
                    return
                status = {'uncertain': 'unknown', 'reject outbox': 'rejected'}.get(m['text'], 'server_accepted')
                ticket = {'state': status, 'metadata': {'id': 'test-quote'}}
                if status == 'rejected':
                    ticket['error_code'] = 'QUOTE_SOURCE_NOT_FOUND'
                self.reply({'data': ticket})
            else:
                assert path == '/api/v1/messages/send-text'
                code = {'invalid fields': 422, 'busy': 429}.get(body['text'])
                if code:
                    self.send_error(code)
                else:
                    self.reply({'data':{'state':'queued','metadata':{'id':'test-ticket'}}})
    def bot(ws):
        try:
            assert ws.request.headers["Authorization"] == "Bearer mock-onebot"
            connected.set()
            private_replies = {}
            def read():
                event = json.loads(ws.recv(timeout=7))
                if event.get('message_type') == 'private' and event.get('raw_message', '').startswith('private '):
                    private_replies[event['raw_message']] = event
                return event

            def call(action, params=None, *, before_inbound=False):
                ws.send(json.dumps({'action':action,'params':params or {},'echo':action}))
                while True:
                    response = read()
                    if before_inbound:
                        assert response.get('post_type') != 'message', 'Old observations must not be forwarded'
                    if response.get('echo') == action: return response

            # A fresh bridge process and no incoming frames: WeRC alone retains both conversations.
            for peer, action, key in [('known-private', 'send_private_msg', 'user_id'),
                                      ('sample@chatroom', 'send_group_msg', 'group_id')]:
                res = call(action, {key: _wxid_to_int(peer), 'message': 'before inbound'}, before_inbound=True)
                assert res['status'] == 'async', res
                assert sent[-1][1]['username'] == peer and sent[-1][1]['account_id'] == 'test-account'
            for msg, http, code, phase in [('invalid fields', 422, 'invalid_request', 'send'),
                    ('busy', 429, 'rate_limited', 'send'),
                    ([{'type': 'image', 'data': {'file': 'base64://YQ=='}}], 415, 'unsupported_media', 'upload')]:
                res = call('send_private_msg', {'user_id': _wxid_to_int('known-private'), 'message': msg}, before_inbound=True)
                assert res['status'] == 'failed', res
                assert res['data']['error'] == {'http_status': http, 'code': code, 'phase': phase}, res
            image = {'type': 'image', 'data': {'file': 'base64://' + GIF_B64, 'name': 'looks-static.png'}}
            for action, peer, key in [('send_group_msg', 'sample@chatroom', 'group_id'),
                                      ('send_private_msg', 'known-private', 'user_id')]:
                offset = len(sent)
                trailing_text = {'type': 'text', 'data': {'text': 'must not send after unknown'}}
                res = call(action, {key: _wxid_to_int(peer), 'message': [image, trailing_text]}, before_inbound=True)
                assert res['status'] == 'failed', res
                assert [p for p, _ in sent[offset:]] == ['/api/v1/media/emoticons', '/api/v1/messages/send-emoticon']
                if key == 'group_id':
                    assert res['data']['error'] == {'phase': 'outbox', 'code': 'outbox_unknown'}, res
                    assert res['data']['receipts'] == [{'kind': 'emoticon', 'state': 'unknown', 'task': 'test-gif-unknown'}], res
                else:
                    error = res['data']['error']
                    assert (error['phase'], error['http_status'], error['werc_code']) == ('send', 501, 'CAPABILITY_NOT_IMPLEMENTED'), res
            invalid = {'type': 'image', 'data': {'file': 'base64://R0lGODlh', 'name': 'looks-static.png'}}
            res = call('send_private_msg', {'user_id': _wxid_to_int('known-private'), 'message': [invalid]}, before_inbound=True)
            assert res['data']['error'] == {'phase': 'upload', 'code': 'unsupported_media',
                                           'http_status': 415, 'werc_code': 'UNSUPPORTED_EMOTICON'}, res
            # No manual sync supplied this group. Wait for the startup worker,
            # querying only via OneBot while the fake stream has sent no events.
            until = time.monotonic() + 7
            while True:
                result_groups = call('get_group_list', before_inbound=True)['data']
                if any(g['group_name'] == 'Auto-discovered group' for g in result_groups):
                    break
                assert time.monotonic() < until, result_groups
                time.sleep(0.05)
            gid = _wxid_to_int('startup-only@chatroom')
            assert call('get_group_info', {'group_id':gid}, before_inbound=True)['data']['group_name'] == 'Auto-discovered group'
            allow_inbound.set()
            events = {}
            while len(events) < 2:
                event = json.loads(ws.recv(timeout=12))
                if event.get('post_type') == 'message': events[event['message_type']] = event
            group = events['group']
            assert group['user_id'] == 0 and group['sender'] == {'user_id': 0, 'nickname': '未标识群成员'}, group
            members = call('get_group_member_list', {'group_id': group['group_id']})['data']
            assert all(member['user_id'] == group['self_id'] for member in members), members
            private = events['private']
            assert 'hello' in str(private['message'])
            response = call('get_friend_list')
            assert response['status']=='ok' and len(response['data'])==2
            by_name = {f['nickname']: f for f in response['data']}
            assert by_name['Test friend'] == {'user_id':private['user_id'],'nickname':'Test friend','remark':'Test remark'}
            assert by_name['Quiet friend']['remark'] == ''
            assert all(f['user_id'] != _wxid_to_int('gh_sample') for f in response['data'])
            response = call('get_group_list')
            assert response['status']=='ok'
            assert next(g['group_name'] for g in response['data'] if g['group_id']==events['group']['group_id']) == 'Second group'
            assert {'Sample group', 'Directory only'} <= {g['group_name'] for g in response['data']}
            later.set()
            while True:
                merged = json.loads(ws.recv(timeout=7))
                if merged.get('post_type') == 'message' and merged.get('message_type') == 'private':
                    break
            assert merged['message_id'] != private['message_id']
            assert merged['message'] == [{'type':'text','data':{'text':'hello\nhello'}}], merged['message']
            for mid, expected in [(private['message_id'], 8), (merged['message_id'], 11)]:
                res = call('send_private_msg', {'user_id':private['user_id'], 'message':quoted(mid)})
                assert res['status'] == 'ok' and res['data']['receipts'][0]['kind'] == 'quote', res
                _, body = sent[-1]
                assert body['message']['position'] == expected, body
            res = call('send_private_msg', {'user_id':private['user_id'], 'message':quoted(merged['message_id'], 'uncertain')})
            assert res['status'] == 'failed' and '原生引用发送未确认' in res['wording'], res
            assert res['data']['error'] == {'phase': 'outbox', 'code': 'outbox_unknown',
                                            'quote_reason': 'quote_send_unconfirmed'}, res
            res = call('send_private_msg', {'user_id':private['user_id'],'message':'offline reply'})
            assert res['status']=='async' and res['data']['receipts'][0]['task']=='test-ticket'
            receive_images.set()
            marker = official = None
            while marker is None or official is None:
                event = json.loads(ws.recv(timeout=7))
                if event.get('post_type') != 'message':
                    continue
                if 'image batch marker' in event['raw_message']:
                    marker = event
                if event['user_id'] == _wxid_to_int('gh_sample'):
                    official = event
            assert official['message_type'] == 'private'
            directory = call('get_conversation_directory')['data']
            assert {'kind':'official','onebot_id':official['user_id'],'display_name':'Sample official'} in directory
            assert [s for s in marker['message'] if s['type'] == 'image'] == [
                {'type': 'image', 'data': {'file': 'base64://' + png_b64}}], marker
            group_turns.set()
            group_events = []
            private_shares = {}
            while len(group_events) < 7 or len(private_shares) < 2:
                event = read()
                if event.get('post_type') == 'message':
                    if event['message_type'] == 'group':
                        group_events.append(event)
                    elif event['raw_message'] not in private_replies:
                        private_shares[event['user_id']] = event['message']
            first, second, context, followup, unresolved, command, share = group_events
            assert first['user_id'] == private['user_id'] == first['sender']['user_id'], first
            assert second['user_id'] == second['sender']['user_id'] == _wxid_to_int('other_member'), second
            assert second['user_id'] != first['user_id'] and not context['user_id'], group_events
            members = call('get_group_member_list', {'group_id': group['group_id']})['data']
            assert {member['user_id'] for member in members} == {first['user_id'], second['user_id'], first['self_id']}, members
            assert share['message'] == [{'type':'text','data':{'text':f'网页分享\n{share_url}'}}], share
            assert private_shares == {
                _wxid_to_int('friend'): [{'type':'text','data':{'text':f'邀请阅读 <说明>\n{app_url}'}}],
                _wxid_to_int('gh_sample'): [{'type':'text','data':{'text':'[图片]'}}],
            }, private_shares
            assert all(e['group_id'] == group['group_id'] and e['rcbridge_single_message'] for e in group_events)
            assert len({e['message_id'] for e in group_events}) == len(group_events)
            assert first['raw_message'] == second['raw_message'] == originals[19]['payload']['message']['text']
            for e in (first, second):
                assert e['message'] == [{'type':'at', 'data':{'qq':str(e['self_id'])}},
                                        {'type':'text', 'data':{'text':'same question'}}]
                looked_up = call('get_msg', {'message_id':e['message_id']})['data']
                assert looked_up['message'] == e['message'] and looked_up['raw_message'] == e['raw_message']
                assert looked_up['sender']['user_id'] == e['user_id'], looked_up
            assert context['message'] == [{'type':'text','data':{'text':'later context only'}}]
            linked, main = followup['message']
            assert linked['type'] == 'reply' and main['data']['text'] == 'follow up question'
            reference = call('get_msg', {'message_id':linked['data']['id']})['data']
            assert reference['sender']['user_id'] == followup['self_id'] and reference['raw_message'] == 'previous bot answer'
            assert unresolved['message'] == [{'type':'text','data':{'text':'question with an unknown reference'}}]
            assert unresolved['rcbridge_quote_preview'] == 'quoted context'
            assert command['raw_message'] == '@Mon3tr\u2005/reset'
            assert command['message'][-1]['data']['text'] == '未标识群成员在群未知中说：/reset'
            for e, pos in [(first, 19), (second, 20)]:
                send_result = call('send_group_msg', {'group_id':e['group_id'], 'message':quoted(e['message_id'], 'group reply')})
                assert send_result['status'] == 'ok' and send_result['data']['receipts'][0]['kind'] == 'quote', send_result
                assert sent[-1][1]['message']['position'] == pos
                assert sent[-1][1]['message']['server_id'] == originals[pos]['payload']['message']['native_message_id']
            # This ID came from before startup and was never in this process's message cache.
            send_result = call('send_group_msg', {'group_id':_wxid_to_int('sample@chatroom'), 'message':quoted(historical_mid)})
            assert send_result['status'] == 'ok' and send_result['data']['receipts'][0]['kind'] == 'quote', send_result
            assert sent[-1][1]['message']['position'] == 6
            for mid, pos in ((historical_share_mid, 5), (share['message_id'], 26),
                             (followup['message_id'], 23), (historical_group_card_mid, 3)):
                card_group = _wxid_to_int(originals[pos]['payload']['target_id'])
                page_offset = len(native_pages)
                reply = call('send_group_msg', {'group_id': card_group, 'message': quoted(mid)})
                assert reply['status'] == 'ok' and reply['data']['receipts'][0]['kind'] == 'quote', reply
                assert sent[-1][0] == '/api/v1/messages/send/quote'
                assert sent[-1][1]['message']['position'] == pos
                assert sent[-1][1]['message']['server_id'] == originals[pos]['payload']['message']['native_message_id']
                if pos in (23, 3):
                    assert ((pos - 1, 1) in native_pages[page_offset:]) == (pos == 3)
            before_send = len(sent)
            reply = call('send_group_msg', {'group_id': share['group_id'], 'message': quoted(share['message_id'], 'card unsupported')})
            assert reply['status'] == 'failed' and reply['data']['error']['werc_code'] == 'QUOTE_SOURCE_TYPE_UNSUPPORTED', reply
            assert len(sent) == before_send + 1 and sent[-1][0] == '/api/v1/messages/send/quote', sent[before_send:]
            for mid, group_id, reason in ((historical_unsupported_mid, _wxid_to_int('sample@chatroom'), 'source_type_unsupported'),
                                          (123456, group['group_id'], 'reply_target_miss'),
                                          (historical_mid, group['group_id'], 'source_scope_mismatch')):
                send_result = call('send_group_msg', {'group_id':group_id, 'message':quoted(mid, 'unquoted group reply')})
                assert send_result['status'] == 'async' and send_result['data']['quote'] == 'omitted', send_result
                assert send_result['data']['quote_reason'] == reason, send_result
                assert sent[-1][0] == '/api/v1/messages/send-text' and sent[-1][1]['text'] == 'unquoted group reply'
            for body, reason in (('reject request', 'quote_upstream_rejected'), ('reject outbox', 'quote_outbox_rejected')):
                before_send = len(sent)
                response = call('send_group_msg', {'group_id':group['group_id'], 'message':quoted(first['message_id'], body)})
                assert response['status'] == 'failed' and response['data']['error']['quote_reason'] == reason, response
                assert len(sent) == before_send + 1 and sent[-1][0] == '/api/v1/messages/send/quote', sent[before_send:]
                if body == 'reject request':
                    assert response['data']['error']['werc_code'] == 'QUOTE_SOURCE_INVALID', response
                else:
                    assert response['data']['error']['werc_code'] == 'QUOTE_SOURCE_NOT_FOUND', response
            send_result = call('send_group_msg', {'group_id':group['group_id'], 'message':quoted(first['message_id'], 'uncertain')})
            assert send_result['data']['error'] == {'phase': 'outbox', 'code': 'outbox_unknown',
                                                    'quote_reason': 'quote_send_unconfirmed'}, send_result
            while len(private_replies) < 5:
                read()
            expected = {
                'private answer to bot': (private['self_id'], 'hello'),
                'private answer to peer': (private['user_id'], 'hello'),
                'private answer to card': (private['user_id'], f'邀请阅读 <说明>\n{app_url}'),
                'private answer to image': (private['user_id'], '[图片]'),
            }
            anchors = set()
            for title, (uid, body) in expected.items():
                e = private_replies[title]
                reply, current = e['message']
                assert reply['type'] == 'reply' and e['user_id'] == private['user_id']
                assert current == {'type': 'text', 'data': {'text': title}}, e
                anchor = reply['data']['id']
                anchors.add(anchor)
                source = call('get_msg', {'message_id': anchor})['data']
                assert source['raw_message'] == body and source['sender']['user_id'] == uid, source
                if title.endswith('image'):
                    assert source['message'] == [{'type': 'image', 'data': {'file': 'base64://' + png_b64}}], source
            assert len(anchors) == 4
            e = private_replies['private cross-room miss']
            assert e['message'] == [{'type':'text','data':{'text':'private cross-room miss'}}], e
            assert e['rcbridge_quote_preview'] == 'the same preview is not proof'
            private_card = private_replies['private answer to bot']['message_id']

            def send_private_quote(mid, text):
                return call('send_private_msg', {'user_id': private['user_id'], 'message': quoted(mid, text)})

            for mid, pos in [(private_card, 30), (historical_private_mid, 4)]:
                offset = len(sent)
                res = send_private_quote(mid, 'quote the card itself')
                assert res['status'] == 'ok' and res['data']['receipts'][0]['kind'] == 'quote', res
                assert len(sent) == offset + 1 and sent[-1][0] == '/api/v1/messages/send/quote', sent[offset:]
                assert sent[-1][1]['message']['position'] == pos
                assert sent[-1][1]['message']['server_id'] == originals[pos]['payload']['message']['native_message_id']

            offset = len(sent)
            res = send_private_quote(private_card, 'old WeRC')
            assert res['status'] == 'async' and res['data']['quote'] == 'omitted', res
            assert res['data']['quote_reason'] == 'source_type_unsupported', res
            assert [path for path, _ in sent[offset:]] == ['/api/v1/messages/send/quote', '/api/v1/messages/send-text']
            assert sent[-1][1]['text'] == 'old WeRC'

            offset = len(sent)
            unsupported_mid = private_replies['private answer to card']['message'][0]['data']['id']
            res = send_private_quote(unsupported_mid, 'unsupported private share')
            assert res['status'] == 'async' and res['data']['quote'] == 'omitted', res
            assert res['data']['quote_reason'] == 'source_type_unsupported', res
            assert len(sent) == offset + 1 and sent[-1][0] == '/api/v1/messages/send-text'
            assert sent[-1][1]['text'] == 'unsupported private share'

            offset = len(sent)
            res = send_private_quote(private_card, 'uncertain')
            assert res['status'] == 'failed' and res['data']['error'] == {
                'phase': 'outbox', 'code': 'outbox_unknown', 'quote_reason': 'quote_send_unconfirmed'}, res
            assert res['data']['receipts'] == [{'kind': 'quote', 'state': 'unknown', 'task': 'test-quote'}], res
            assert len(sent) == offset + 1 and sent[-1][0] == '/api/v1/messages/send/quote', sent[offset:]
            for action in ('send_group_forward_msg', 'send_private_forward_msg', 'delete_msg'):
                assert call(action)['status'] == 'failed'
            rich_turns.set()
            by_format = {}
            notice = private_text = None
            while len(by_format) < 8 or notice is None or private_text is None:
                event = read()
                if event.get('notice_type') == 'rcbridge_wechat':
                    notice = event
                elif event.get('rcbridge_format'):
                    assert event['message_type'] == 'group' and event['group_id'] == _wxid_to_int('enterprise@im.chatroom')
                    by_format[event['rcbridge_format']] = event
                elif event.get('raw_message') == '可以发一下邀请链接吗？':
                    private_text = event
            for kind, seg, data in [('voice', 'record', voice_bytes), ('video', 'video', video_bytes), ('short_video', 'video', video_bytes), ('emoticon', 'image', GIF_BYTES)]:
                assert by_format[kind]['message'] == [{'type': seg, 'data': {'file': 'base64://' + base64.b64encode(data).decode()}}]
            file = next(s['data'] for s in by_format['file']['message'] if s['type'] == 'file')
            assert file['name'] == '示例.txt'
            assert by_format['file']['raw_message'] == '[文件] 示例.txt'
            assert urlsplit(file['url']).hostname == '127.0.0.1'
            client = build_opener(ProxyHandler({}))
            with client.open(file['url'], timeout=4) as download:
                assert download.read() == file_bytes and download.headers['Content-Type'] == 'application/octet-stream'
            try: client.open(file['url'].rsplit('/', 1)[0] + '/' + 'x' * 32, timeout=4)
            except HTTPError as e: assert e.code == 404
            else: raise AssertionError('Unissued attachment capability was accepted')
            assert by_format['contact']['raw_message'] == '[名片] Example contact'
            assert by_format['location']['raw_message'] == '[位置] Example place'
            assert 'Alice：Nested hello' in by_format['forward']['raw_message']
            assert '[转发内视频]' in by_format['forward']['raw_message']
            assert by_format['short_video']['raw_message'] == '[微信短视频]'
            assert notice['post_type'] == 'notice' and notice['sub_type'] == 'revoke'
            assert notice['rcbridge_summary'] == '[撤回]' and 'message' not in notice
            result.put(True)
        except Exception as e:result.put(e)
        finally: finished.set()
    with ThreadingHTTPServer(('127.0.0.1',0),Fake) as w, serve(bot,'127.0.0.1',0) as ws, tempfile.TemporaryDirectory() as tmp:
        for server in (w,ws):threading.Thread(target=server.serve_forever,daemon=True).start()
        cfg=json.loads((bundle/'app/bridge/config.example.json').read_text('utf8'));cfg.update(web_port=0,werc_account_id='test-account',werc_token='demo',werc_base_url=f'http://127.0.0.1:{w.server_port}/api/v1',message_source='werc',send_method='werc',buffer_seconds=0.1,onebot_token="mock-onebot",onebot_ws_url=f'ws://127.0.0.1:{ws.socket.getsockname()[1]}/ws',bot_nicknames=['Mon3tr'],bot_wxid='',astrbot_config_file='');(Path(tmp)/'config.json').write_text(json.dumps(cfg),'utf8')
        with patch.multiple(bridge_state, _msg_id_path=Path(tmp)/'data'/'onebot_message_id',
                            _msg_id_seq=bridge_state._MSG_ID_START, _msg_id_limit=bridge_state._MSG_ID_START):
            message = originals[6]['payload']['message']
            historical_mid = bridge_state.werc_message_id(('test-account', 'sample@chatroom', message['native_message_id']), 6)
            message = originals[5]['payload']['message']
            historical_share_mid = bridge_state.werc_message_id(('test-account', 'sample@chatroom', message['native_message_id']), 5)
            message = originals[4]['payload']['message']
            historical_private_mid = bridge_state.werc_message_id(('test-account', 'friend', message['native_message_id']), 4)
            message = originals[3]['payload']['message']
            historical_group_card_mid = bridge_state.werc_message_id(('test-account', 'sample@chatroom', message['native_message_id']), 3)
            message = originals[7]['payload']['message']
            historical_unsupported_mid = bridge_state.werc_message_id(('test-account', 'sample@chatroom', message['native_message_id']), 7)
        proc=subprocess.Popen([str(bundle/'python/python.exe'),'-I','-B','-X','utf8',str(bundle/'app/desktop/desktop_service.py')],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=dict(os.environ,RCBRIDGE_SESSION=key,RCBRIDGE_HOME=tmp),text=True,encoding='utf8')
        try:
            line=proc.stdout.readline();assert line.startswith('RCBRIDGE_READY'),line
            req=Request('http://127.0.0.1:'+line.split()[1]+'/start',method='POST',headers={'X-RCBridge-Session':key});opener=build_opener(ProxyHandler({}));
            base=req.full_url.rsplit('/',1)[0]; headers={'X-RCBridge-Session':key}
            refresh = Request(base+'/api/refresh-people', data=b'{}', headers=headers, method='POST')
            assert json.load(opener.open(refresh, timeout=5))['groups'] == 1
            people=json.load(opener.open(Request(base+'/api/people',headers=headers),timeout=3));assert not people['astrbot_enabled']
            assert people['friend_directory'] and not people['astrbot_available']
            page = opener.open(Request(base+'/', headers=headers), timeout=3).read().decode('utf-8')
            assert 'data-sub="directory"' in page and 'id="directoryBody"' in page
            try: opener.open(base+'/api/contact-directory', timeout=3)
            except HTTPError as e: assert e.code == 403
            else: raise AssertionError('Unprotected desktop friend directory')
            directory_req = Request(base+'/api/contact-directory', headers=headers)
            desktop_directory = json.load(opener.open(directory_req, timeout=5))
            assert not desktop_directory['friend_only']
            by_category = {row['category']:row for row in desktop_directory['contacts']}
            assert set(by_category) == {'friend','group','subscription','enterprise'}
            assert by_category['friend']['remark'] == 'Test remark'
            assert by_category['group']['identifier'] == people['groups'][0]['gid']
            assert by_category['subscription']['identifier'] == 'gh_sample'
            assert by_category['enterprise']['identifier'] == 'sample@openim'
            categorized['account_id'] = 'different-account'
            try: opener.open(directory_req, timeout=5)
            except HTTPError as e: assert e.code == 400
            else: raise AssertionError('Desktop directory accepted another account')
            categorized['account_id'] = 'test-account'
            directory_enabled = False
            fallback = json.load(opener.open(directory_req, timeout=5))
            assert fallback['friend_only'] and {row['nickname'] for row in fallback['contacts']} == {'Test friend','Quiet friend'}
            assert [(g['session'], g['name']) for g in people['groups']] == [('sample@chatroom', 'sample@chatroom')]
            previous_id = people['groups'][0]['gid']
            def contact(username, nickname, remark=None, deleted=0):
                return {'record_type':'contact','record':{'anchor':{'username':username},
                        'nickname':nickname,'remark':remark,'delete_flag':deleted}}
            directory = {'schema_version':1,'account_id':'test-account', 'data_mode':'local_directory_cache',
                         'selection':{'kind':'contacts'},'rows':[
                             contact('sample@chatroom', 'Default title', 'Real group title'),
                             contact('other@chatroom', 'Second group'),
                             contact('deleted@chatroom', 'Deleted group', deleted=1),
                             contact('friend', 'Private contact'),
                         ]}
            def import_names(document):
                request = Request(base+'/api/group-names/import', data=json.dumps(document).encode(), headers=headers)
                return json.load(opener.open(request, timeout=5))
            try: import_names(dict(directory, account_id='different-account'))
            except HTTPError as e: assert e.code == 400
            else: raise AssertionError('Imported another WeRC account')
            assert import_names(directory)['imported'] == 2
            roster = json.load(opener.open(Request(base+'/api/people',headers=headers),timeout=3))['groups']
            assert {g['session']:g['name'] for g in roster} == {'sample@chatroom':'Real group title','other@chatroom':'Second group'}
            assert next(g['gid'] for g in roster if g['session']=='sample@chatroom') == previous_id
            path = Path(tmp)/'data/werc_conversation_directory.json'
            saved_names = json.loads(path.read_text('utf8'))['test-account']['groups']
            assert saved_names == {'sample@chatroom':'Real group title','other@chatroom':'Second group'}
            sync = Request(base+'/api/group-names/sync', data=b'{}', headers=headers)
            assert json.load(opener.open(sync, timeout=5))['imported'] == 2
            roster = json.load(opener.open(Request(base+'/api/people', headers=headers), timeout=3))['groups']
            assert next((g['gid'], g['name']) for g in roster if g['session']=='sample@chatroom') == (previous_id, 'Synced title')
            assert {g['session'] for g in roster} == {'sample@chatroom', 'other@chatroom', 'directory-only@chatroom'}
            before = path.read_bytes()
            group_response['data'] = {}
            assert json.load(opener.open(sync, timeout=5))['imported'] == 0
            group_response.update(account_id='different-account', data={'sample@chatroom':'Wrong title'})
            try: opener.open(sync, timeout=5)
            except HTTPError as e: assert e.code == 400
            else: raise AssertionError('Synced another WeRC account')
            assert path.read_bytes() == before
            directory_enabled = True
            assert not sent  # discovery before starting never forwards or sends an observation
            toggle = Request(base+'/api/session-toggle', data=b'{"session":"sample@chatroom","muted":true}', headers=headers, method='POST')
            assert json.load(opener.open(toggle, timeout=3))['muted']
            assert any(g['session']=='sample@chatroom' and g['muted'] for g in json.load(opener.open(Request(base+'/api/people', headers=headers), timeout=3))['groups'])
            try:opener.open(Request(base+'/api/astrbot-restart',headers=headers,method='POST'),timeout=3)
            except HTTPError as e:assert e.code==409
            else:raise AssertionError('generic mode allowed AstrBot restart')
            assert json.load(opener.open(req,timeout=5))['ok'];out=result.get(timeout=17)
            if isinstance(out,Exception):raise out
            text, quote = '/api/v1/messages/send-text', '/api/v1/messages/send/quote'
            upload_gif, send_gif = '/api/v1/media/emoticons', '/api/v1/messages/send-emoticon'
            expected = [text]*4 + ['/api/v1/media/images'] + [upload_gif, send_gif]*2 + [upload_gif] + [quote]*3 + [text] + [quote]*8 + [text]*3 + [quote]*3
            expected += [quote, quote, quote, text, text, quote]
            assert [path for path, _ in sent] == expected, sent
            assert any(path == text and body.get('username') == 'friend' and body.get('text') == 'offline reply' for path, body in sent)
            assert image_calls == [('POST', i) for i in range(12, 17)] + [('GET', 16)] * 2, image_calls
            dashboard = json.load(opener.open(Request(base+'/status', headers=headers), timeout=5))['log']
            for status, code, retryable in image_errors.values():
                logs = [line for line in dashboard.splitlines() if code in line]
                assert len(logs) == 1, logs
                assert ('取图暂忙' if status == 429 else '取图不可重试') in logs[0], logs
                assert f'HTTP {status}' in logs[0] and f'retryable={str(retryable).lower()}' in logs[0], logs
                assert '未自动重试' in logs[0], logs
            assert 'do not log payload' not in dashboard
            print('PASS: text, exact quotes, group IDs, structured cards, local file capability, media and notice projections, unsupported actions and send receipts')
        finally:
            receive_images.set()
            group_turns.set()
            rich_turns.set()
            finished.set()
            proc.stdin.close()
            try:
                proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise
            finally:
                ws.shutdown()
                w.shutdown()

@contextmanager
def packaged_service(bundle, profile):
    key = uuid.uuid4().hex
    opener = build_opener(ProxyHandler({}))
    with subprocess.Popen([str(bundle/'python/python.exe'), '-I', '-B', '-X', 'utf8',
            str(bundle/'app/desktop/desktop_service.py')], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=dict(os.environ, RCBRIDGE_SESSION=key, RCBRIDGE_HOME=str(profile)),
            text=True, encoding='utf8') as proc:
        try:
            line = proc.stdout.readline(); assert line.startswith('RCBRIDGE_READY'), line
            port = int(line.split()[1])
            base = f'http://127.0.0.1:{port}'

            def call(url, data=None, authorized=True):
                body = json.dumps(data).encode() if data is not None else None
                headers = {'X-RCBridge-Session': key} if authorized else {}
                return json.load(opener.open(Request(base + url, data=body, headers=headers), timeout=5))

            call.port = port
            yield call
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise


def run_startup(bundle, *, retry_manual=False):
    """Exercise startup preferences or an explicit retry after a failed WeRC probe."""
    ready = threading.Event()
    checks = queue.Queue()
    stream = threading.Event()

    class StartupWeRC(BaseHTTPRequestHandler):
        def log_message(self, *args): pass

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == '/api/v1/messages/native/stream':
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                stream.set()
                return
            if path == '/api/v1/messages/native':
                first = checks.empty()
                checks.put(True)
                unavailable = not ready.is_set() if retry_manual else first
                if unavailable:
                    self.send_error(503)
                    return
                body = b'{"data_mode":"native_observations","data":[],"next_cursor":0}'
            elif path == '/api/v1/contacts':
                body = b'{"data":[]}'
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(body)

    with (ThreadingHTTPServer(('127.0.0.1', 0), StartupWeRC) as w,
          socket.socket() as listener, tempfile.TemporaryDirectory() as tmp):
        # Reserve a port but don't listen until both services are ready.
        listener.bind(('127.0.0.1', 0))
        threading.Thread(target=w.serve_forever, daemon=True).start()
        path = Path(tmp) / 'config.json'
        cfg = json.loads((bundle / 'app/bridge/config.example.json').read_text('utf8'))
        cfg.pop('auto_start_bridge', None)  # older profiles have no flags
        cfg.pop('window_close_behavior', None)
        cfg.update(web_port=0, werc_account_id='test-account', werc_token='demo',
                   werc_base_url=f'http://127.0.0.1:{w.server_port}', message_source='werc', send_method='werc',
                   onebot_ws_url=f'ws://127.0.0.1:{listener.getsockname()[1]}/ws', astrbot_config_file='')
        path.write_text(json.dumps(cfg), 'utf8')
        try:
            if retry_manual:
                run_manual_retry(tmp, bundle, listener, ready, stream, checks)
                return
            for automatic in (False, True):
                with packaged_service(bundle, tmp) as call:
                    settings = call('/api/startup')
                    assert settings == {'ok': True, 'launch_at_logon': False, 'auto_start_bridge': automatic,
                                        'window_close_behavior': 'exit' if automatic else 'tray'}, settings
                    assert call('/status')['running'] == automatic
                    if automatic:
                        assert stream.wait(9), 'Automatic bridge did not recover from WeRC 503'
                        assert checks.qsize() >= 3  # failed probe, successful probe, ready cursor
                    else:
                        assert checks.empty()
                        for body, authorized, expected in [({'auto_start_bridge': True}, False, 403),
                                                            ({'auto_start_bridge': 'true'}, True, 400),
                                                            ({'window_close_behavior': 'exit'}, False, 403),
                                                            ({'window_close_behavior': 'ask'}, True, 400),
                                                            ({'window_close_behavior': True}, True, 400)]:
                            try: call('/api/startup', body, authorized=authorized)
                            except HTTPError as e: assert e.code == expected
                            else: raise AssertionError('Accepted an invalid startup setting')
                        assert json.loads(path.read_text('utf8')) == cfg
                        close_mode = call('/api/startup', {'window_close_behavior': 'exit'})
                        assert close_mode['window_close_behavior'] == 'exit' and not close_mode['auto_start_bridge']
                        updated = call('/api/startup', {'auto_start_bridge': True})
                        assert updated['auto_start_bridge'] and not updated['launch_at_logon']
                        assert not call('/status')['running']  # next launch, not now
                        assert json.loads(path.read_text('utf8')) == dict(cfg, auto_start_bridge=True, window_close_behavior='exit')
        finally:
            w.shutdown()
    print('PASS: saved startup and close preferences, older profile defaults, automatic bridge on next launch, WeRC boot order')


def run_manual_retry(profile, bundle, listener, ready, stream, checks):
    replies = queue.Queue()

    def onebot(ws):
        ws.send(json.dumps({'action': 'get_login_info', 'echo': 'startup-retry'}))
        replies.put(json.loads(ws.recv(timeout=4)))
        for _ in ws:
            pass

    with packaged_service(bundle, profile) as call:
        assert call('/start', {})['ok']
        checks.get(timeout=5)
        deadline = time.monotonic() + 5
        while call('/status')['running']:
            assert time.monotonic() < deadline, 'First start did not fail on WeRC 503'
            time.sleep(.05)
        assert not call('/status')['ob_connected'] and not stream.is_set()
        # Allow the old client's 5-second reconnect wait to elapse. Otherwise
        # a retry could appear to work by reviving the still-sleeping thread.
        time.sleep(5.5)
        listener.listen()
        with serve(onebot, sock=listener) as ws:
            thread = threading.Thread(target=ws.serve_forever, daemon=True)
            thread.start()
            try:
                ready.set()
                assert call('/start', {})['ok']
                assert stream.wait(5), 'Second start did not connect to WeRC'
                try:
                    response = replies.get(timeout=5)
                except queue.Empty:
                    raise AssertionError('OneBot did not connect after the second Start') from None
                assert response['echo'] == 'startup-retry' and response['retcode'] == 0, response
                assert call('/status')['ob_connected']
            finally:
                call('/stop', {})
                ws.shutdown()
                thread.join()
    print('PASS: manual startup retry after WeRC and OneBot were both unavailable')


def run_control_port_collision(bundle):
    config = json.loads((bundle/'app/bridge/config.example.json').read_text('utf8'))
    config.update(web_port=0, auto_start_bridge=False)
    with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
        (Path(first)/'config.json').write_text(json.dumps(config), 'utf8')
        with packaged_service(bundle, first) as left:
            (Path(second)/'config.json').write_text(json.dumps(dict(config, web_port=left.port)), 'utf8')
            with packaged_service(bundle, second) as right:
                assert left.port != right.port
                assert not left('/status')['running'] and not right('/status')['running']
                try: right('/status', authorized=False)
                except HTTPError as e: assert e.code == 403
                else: raise AssertionError('The fallback port accepted a request without a session key')
    print('PASS: occupied preferred port stays isolated and the fallback requires authorization')


if __name__ == '__main__':
    bundle = Path(sys.argv[1]).resolve()
    run_control_port_collision(bundle)
    run(bundle)
    run_startup(bundle)
    run_startup(bundle, retry_manual=True)
