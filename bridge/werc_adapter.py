"""WeRC v1.2 public HTTP adapter. No access to WeChat processes or databases."""
import base64
import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

import requests

import state

from state import _wxid_to_int

log = logging.getLogger('ob11-bridge')
MEDIA = {'image': ('images', 'image'), 'file': ('files', 'file'), 'video': ('videos', 'video'), 'record': ('audio', 'voice')}
# Native read routes with a OneBot projection. Type 49 needs a confirmed file projection.
QUOTE_MEDIA = {3: ('image', 'image', 'image/', '[图片]'),
               34: ('voice', 'record', 'audio/', '[语音]'),
               43: ('video', 'video', 'video/', '[视频]'),
               47: ('emoticon', 'image', 'image/', '[表情]'),
               49: ('file', 'file', 'application/octet-stream', '[文件]'),
               62: ('video', 'video', 'video/', '[微信短视频]')}
MEDIA_LOCK = threading.Lock()
MEDIA_BYTES_LIMIT = 8 * 1024**2
NOTICE_LABELS = {37: '好友验证', 50: '通话', 10000: '系统通知', 10002: '系统通知',
                 'red_packet': '红包', 'transfer': '转账', 'revoke': '撤回',
                 'friend_request': '好友验证', 'call': '通话', 'system': '系统通知'}


WECHAT_ID = re.compile(r'[A-Za-z0-9_.@-]{1,127}')
WERC_ERROR_CODE = re.compile(r'[A-Za-z][A-Za-z0-9_.-]{0,63}\Z')
HTTP_ERRORS = {
    422: ('invalid_request', '请求字段不符合 WeRC 接口要求'),
    429: ('rate_limited', 'WeRC 忙或已达限额，未自动重试'),
    415: ('unsupported_media', 'WeRC 不支持该媒体类型或格式'),
}



def native_server_id(value):
    if (isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,19}', value)
            and int(value) < 2**64):
        return value
    return ''


def is_werc_group(peer):
    return peer.endswith(('@chatroom', '@im.chatroom'))


def quote_server_id(value):
    if (isinstance(value, str) and re.fullmatch(r'-[1-9][0-9]{0,18}', value)
            and int(value) >= -(2**63)):
        return str(int(value) + 2**64)
    return native_server_id(value)


def werc_sender_id(event):
    """Map normalized WeRC authors the same way for live events and message lookup."""
    if event['_wercOutgoing']:
        return state._self_id_int
    uid = _wxid_to_int(event['senderWxid'])
    return uid if uid != state._self_id_int else 0


def native_group_body(raw):
    if not isinstance(raw, str):
        return raw
    sender, separator, body = raw.partition(':\n')
    if separator and WECHAT_ID.fullmatch(sender) and not is_werc_group(sender):
        return body  # Normalize the native envelope for display, never use it as identity.
    return raw


def _xml_app(metadata):
    """Read only a direct appmsg, without processing external or internal entities."""
    if (not isinstance(metadata, str) or len(metadata) > 16383
            or re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', metadata, re.I)):
        return None
    try:
        root = ElementTree.fromstring(metadata)
    except (ElementTree.ParseError, ValueError):
        return None
    return root if root.tag == 'appmsg' else _only(root, 'appmsg') if root.tag == 'msg' else None


def _only(parent, tag):
    matches = parent.findall(tag) if parent is not None else []
    return matches[0] if len(matches) == 1 else None


def _leaf(parent, tag):
    item = _only(parent, tag)
    return (item.text or '') if item is not None and len(item) == 0 else ''


def native_quote_fields(metadata, *, peer=None):
    app = _xml_app(metadata)
    if _leaf(app, 'type').strip() != '57':
        return None
    ref = _only(app, 'refermsg')
    bound = _leaf(ref, 'fromusr')
    target = quote_server_id(_leaf(ref, 'svrid').strip()) if not peer or not bound or bound == peer else ''
    return _leaf(app, 'title'), target, _leaf(ref, 'content')


def _display(value, limit=320):
    return value.strip()[:limit] if isinstance(value, str) else ''


def _media_label(kind):
    return QUOTE_MEDIA.get(kind, ('', '', '', '[原消息不可用]'))[3] if type(kind) is int else '[原消息不可用]'


def _forward_preview(card, depth=0):
    title = _display(card.get('title'), 120)
    lines = ['[合并转发]' + (' ' + title if title else '')] if depth == 0 else []
    entries = card.get('entries')
    if isinstance(entries, list):
        for item in entries[:12 if depth == 0 else 4]:
            if not isinstance(item, dict):
                continue
            author = _display(item.get('author'), 60)
            detail = item.get('detail')
            detail = detail if isinstance(detail, dict) else {}
            body = _display(item.get('text'), 240) or _display(detail.get('title'), 120)
            if not body:
                body = ('[转发内图片]' if item.get('image_available') is True else
                        '[转发内视频]' if item.get('video_available') is True else
                        '[转发内附件]' if item.get('file_available') is True else '[非文本条目]')
            lines.append((author + '：' if author else '') + body)
            nested = item.get('nested')
            if depth == 0 and isinstance(nested, dict):
                lines.extend('  ' + x for x in _forward_preview(nested, 1))
        omitted = card.get('omitted')
        if len(entries) > (12 if depth == 0 else 4) or (type(omitted) is int and omitted > 0) or card.get('depth_limited'):
            lines.append('[其余条目未展开]')
    return lines


def _card_summary(kind, card, metadata):
    """Return (summary, format, file, notice). No raw XML is forwarded."""
    variant = card.get('kind')
    if variant == 'contact' or kind == 42:
        name = _display(card.get('nickname'), 120)
        return '[名片]' + (' ' + name if name else ''), 'contact', False, ''
    if variant == 'location' or kind == 48:
        values = dict.fromkeys(_display(card.get(k), 160) for k in ('place_name', 'label'))
        label = ' · '.join(value for value in values if value)
        if not label:
            try:
                lat, lon = float(card.get('latitude', 'nan')), float(card.get('longitude', 'nan'))
                if -90 <= lat <= 90 and -180 <= lon <= 180:
                    label = f'{lat}, {lon}'
            except (ValueError, TypeError):
                pass
        return '[位置]' + (' ' + label if label else ''), 'location', False, ''
    if variant == 'forward':
        return '\n'.join(_forward_preview(card))[:4000], 'forward', False, ''
    if variant == 'record':
        detail = card.get('detail')
        category = detail.get('kind') if isinstance(detail, dict) else ''
        if isinstance(category, str) and category in NOTICE_LABELS:
            return '[' + NOTICE_LABELS[category] + ']', category, False, category
    if type(kind) is int and kind in NOTICE_LABELS:
        category = {37: 'friend_request', 50: 'call'}.get(kind, 'system')
        return '[' + NOTICE_LABELS[kind] + ']', category, False, category
    if kind == 49:
        app = _xml_app(metadata)
        if _leaf(app, 'type').strip() == '6':
            name = _display(_leaf(app, 'title'), 180)
            return '[文件]' + (' ' + name if name else ''), 'file', True, ''
        return '[其他微信卡片]', 'unknown_card', False, ''
    return f'[未支持的微信消息类型 {kind}]', 'unknown', False, 'unsupported'


def _mentions_login_account(mentions, login_id):
    """None means unavailable, not a verified absence of mentions."""
    if not isinstance(mentions, dict) or mentions.get('source') != 'wechat_message_database':
        return None
    members = mentions.get('member_ids')
    if (not isinstance(members, list) or len(members) > 256 or type(mentions.get('all')) is not bool
            or not all(isinstance(member, str) and WECHAT_ID.fullmatch(member) and '@' not in member
                       for member in members)):
        return None
    return login_id in members  # @all must never trigger a direct mention to the Bot.


def sse_events(lines):
    kind, parts = '', []
    for line in lines:
        line = line.decode('utf-8') if isinstance(line, bytes) else line
        if not line:
            if parts: yield kind, json.loads('\n'.join(parts))
            kind, parts = '', []
        elif line.startswith('event:'): kind = line[6:].strip()
        elif line.startswith('data:'): parts.append(line[5:].lstrip(' '))


def onebot_segments(message, auto_escape=False):
    if not isinstance(message, str):
        return message
    if auto_escape:
        return [{'type': 'text', 'data': {'text': message}}]

    def unescape(value, parameter=False):
        if parameter:
            value = value.replace('&#44;', ',')
        return value.replace('&#91;', '[').replace('&#93;', ']').replace('&amp;', '&')

    chain = []
    for i, part in enumerate(re.split(r'(\[CQ:[^\[\]]*\])', message)):
        if not part:
            continue
        if not i % 2:
            if '[CQ:' in part:
                raise ValueError('无效的 CQ 消息段；原样发送请使用 auto_escape')
            chain.append({'type': 'text', 'data': {'text': unescape(part)}})
            continue
        kind, *fields = part[4:-1].split(',')
        if kind not in {*MEDIA, 'at', 'reply'}:
            raise ValueError(f'不支持的 OneBot 段：{kind}')
        data = {}
        for field in fields:
            key, sep, value = field.partition('=')
            if not sep or not key or key in data:
                raise ValueError('无效的 CQ 参数')
            data[key] = unescape(value, parameter=True)
        chain.append({'type': kind, 'data': data})
    return chain


def onebot_is_group(action, params):
    """Resolve the OneBot send action's destination type."""
    if action != 'send_msg':
        return action == 'send_group_msg'
    if 'message_type' in params:
        return params['message_type'] == 'group'
    return 'group_id' in params


class WeRCError(ValueError):
    def __init__(self, path, status, upstream_code=None, *, retryable=None):
        self.status = status
        self.code, detail = HTTP_ERRORS.get(status, ('http_error', '检查账号、授权范围及连接状态'))
        self.upstream_code = upstream_code if isinstance(upstream_code, str) and WERC_ERROR_CODE.fullmatch(upstream_code) else None
        self.retryable = retryable if type(retryable) is bool else None
        if self.upstream_code == 'RECEIVED_MEDIA_INVALID':
            detail = '媒体元数据无效或不受支持'
        elif self.upstream_code == 'RECEIVED_MEDIA_BUSY':
            detail = '另一项媒体下载正在进行'
        upstream = f'，错误码 {self.upstream_code}' if self.upstream_code else ''
        super().__init__(f'WeRC {path}: HTTP {status}{upstream}（{detail}）')


class WeRC:
    name = 'werc'

    def __init__(self, address, token, account):
        url = urlsplit(address)
        if url.scheme not in ('http', 'https') or url.hostname not in ('localhost', '127.0.0.1', '::1') or url.username or url.password or url.query or url.fragment or url.path.rstrip('/') not in ('', '/api/v1'):
            raise ValueError('WeRC 地址必须是本机 HTTP(S) 服务根地址')
        if not token or not account:
            raise ValueError('请在连接设置填写 WeRC 账号 ID 与授权令牌，并重新打开桌面端')
        self.base_url, self.token, self.account = f'{url.scheme}://{url.netloc}', token, account
        # This cache belongs to the account-bound adapter, not the shared name/legacy-source cache.
        self._sessions = {}
        self._member_ids = {}
        self._session_lock = threading.Lock()
        self._history_lock = threading.Lock()
        self._history_after = 0

    @classmethod
    def from_config(cls, cfg):
        return cls(cfg.get('werc_base_url', 'http://127.0.0.1:5031'), cfg.get('werc_token', ''), cfg.get('werc_account_id', ''))

    def request(self, method, path, **kw):
        headers = {'Authorization': 'Bearer ' + self.token, **kw.pop('headers', {})}
        with requests.Session() as session:
            session.trust_env = False
            response = session.request(method, self.base_url + '/api/v1/' + path, headers=headers,
                                       allow_redirects=False, timeout=kw.pop('timeout', (4, 35)), **kw)
        if not 200 <= response.status_code < 300:
            try:
                body = response.json()
                error = body.get('error') if isinstance(body, dict) else None
                if not isinstance(error, dict):
                    error = {}
            except (ValueError, TypeError):
                error = {}
            response.close()
            raise WeRCError(path, response.status_code, error.get('code'), retryable=error.get('retryable'))
        return response

    def page(self, after, limit=100, **kw):
        data = self.request('GET', 'messages/native', params={'account_id': self.account, 'after': after, 'limit': limit}, **kw).json()
        if (not isinstance(data, dict) or data.get('data_mode') != 'native_observations'
                or not isinstance(data.get('data'), list)
                or type(data.get('next_cursor')) is not int or data['next_cursor'] < 0):
            raise ValueError('不是 WeRC 原生接收页')
        return data

    def check(self):
        try:
            self.page(-1, 1)
            return True, 200, 'WeRC 原生观测接口已授权（不代表微信在线）'
        except WeRCError as e:
            return False, e.status, str(e)
        except ValueError as e:
            return False, 400, str(e)
        except requests.RequestException as e:
            return False, 0, str(e)

    def detect_identity(self):
        rows = self.page(-1, 1)['data']
        wxid = rows[-1]['payload']['sender_id'] if rows else ''
        return {'ok': bool(wxid), 'wxid': wxid, 'nicknames': [], 'source': 'WeRC', 'error': '' if wxid else '暂无原生观测，无法确认登录身份'}

    def fetch_contacts(self):
        rows = self.request('GET', 'contacts', params={'account_id': self.account}).json()['data']
        return [{'username': x['username'], 'displayName': x.get('remark') or x.get('nickname') or x['username']} for x in rows]

    def fetch_group_names(self):
        try:
            return self.request('GET', 'contacts/group-names', params={'account_id': self.account}).json()
        except WeRCError as e:
            if e.status in (401, 403):
                raise ValueError('请在 WeRC 重新签发勾选了「允许同步群名」的令牌，并在 RCBridge 导入。') from None
            if e.status == 404:
                raise ValueError('请使用支持群名同步的 WeRC，并确认已绑定当前微信来源；也可手动导入 JSON。') from None
            raise

    def fetch_friends(self):
        try:
            document = self.request('GET', 'contacts/friends', params={'account_id': self.account}).json()
        except WeRCError as e:
            if e.status in (401, 403):
                raise ValueError('好友列表未授权：请在 WeRC 签发勾选了「允许读取好友列表」的令牌。') from None
            if e.status == 404:
                raise ValueError('好友目录不可用：需要支持好友列表的 WeRC，并绑定当前微信来源。旧版通讯录无法确认好友关系。') from None
            raise
        if (not isinstance(document, dict) or document.get('account_id') != self.account
                or document.get('data_mode') != 'local_friend_directory'
                or not isinstance(document.get('data'), list)):
            raise ValueError('WeRC 未返回当前授权账号的好友目录。')
        return document['data']

    def fetch_directory(self):
        document = self.request('GET', 'contacts/directory', params={'account_id': self.account}).json()
        if (not isinstance(document, dict) or document.get('account_id') != self.account
                or document.get('data_mode') != 'local_categorized_directory'
                or not isinstance(document.get('data'), list)):
            raise ValueError('WeRC 未返回当前授权账号的分类通讯录。')
        return document['data']

    def fetch_group_members(self, room):
        # No verified member identities in a native room envelope or contact snapshot.
        return []

    def fetch_messages(self, *a, **kw):
        return {'messages': []}  # Never substitute snapshot history for native observations.

    def native_peer(self, row, *, include_outgoing=False):
        payload = row.get('payload') if isinstance(row, dict) else None
        if (not isinstance(payload, dict) or payload.get('account_id') != self.account
                or payload.get('schema_version') != 3):
            return ''
        route = payload.get('route')
        peer, me = payload.get('target_id'), payload.get('sender_id')
        if (not isinstance(route, dict) or route.get('conversation') != peer or peer == me
                or not all(isinstance(x, str) and WECHAT_ID.fullmatch(x) for x in (peer, me))):
            return ''
        endpoints = route.get('sender'), route.get('receiver')
        if endpoints == (peer, me) or (include_outgoing and endpoints == (me, peer)):
            return peer
        return ''

    def _remember_sessions(self, peers):
        with self._session_lock:
            for peer in peers:
                if not peer:
                    continue
                key = (_wxid_to_int(peer), is_werc_group(peer))
                if self._sessions.setdefault(key, peer) != peer:
                    self._sessions[key] = None  # Known collisions must not route to either target.

    def _remember_group_author(self, event):
        if not event['_roomEnvelope'] or not event['senderWxid'] or not werc_sender_id(event):
            return
        member = event['senderWxid']
        key = (event['sessionId'], _wxid_to_int(member))
        with self._session_lock:
            if self._member_ids.setdefault(key, member) != member:
                self._member_ids[key] = None

    def _mention_member(self, peer, value):
        if not str(value).isdigit():
            return None
        with self._session_lock:
            return self._member_ids.get((peer, int(value)))

    def _resolve_session(self, ob_id, group):
        key = (ob_id, group)
        with self._history_lock:
            with self._session_lock:
                if key in self._sessions:
                    return self._sessions[key]
            # Build the ID index from durable observations without forwarding them or
            # changing the SSE cursor. Bound the scan to the current head.
            head = self.page(-1, 1)['next_cursor']
            after = self._history_after
            peers = set()
            while after < head:
                page = self.page(after)
                if not page['data'] or page['next_cursor'] <= after:
                    raise ValueError('WeRC 原生会话历史分页未推进')
                peers.update(self.native_peer(row, include_outgoing=True) for row in page['data'])
                after = page['next_cursor']
            self._remember_sessions(peers)
            self._history_after = after
            with self._session_lock:
                return self._sessions.get(key)

    def recent_groups(self):
        # Inspect a bounded window of observations, without forwarding old messages.
        head = self.page(-1, 1)['next_cursor']
        after = max(0, head - 300)
        rooms = set()
        while after < head:
            page = self.page(after)
            for row in page['data']:
                peer = self.native_peer(row)
                if is_werc_group(peer):
                    rooms.add(peer)
            next_pos = page['next_cursor']
            if next_pos <= after:
                break
            after = next_pos
        return rooms

    def event(self, row, name_of, *, for_lookup=False):
        peer = self.native_peer(row, include_outgoing=for_lookup)
        if not peer:
            return None
        p = row['payload']
        room, msg = is_werc_group(peer), p.get('message')
        if not isinstance(msg, dict) or type(kind := msg.get('message_type', 1)) is not int:
            return None
        card = row.get('card')
        if not isinstance(card, dict):
            card = {}
        text = msg.get('text') or ''
        metadata = msg.get('metadata')
        if room:
            metadata = native_group_body(metadata)
        reference, notice = None, ''
        media_kind = kind if kind in QUOTE_MEDIA and kind != 49 else None
        format_name = {1: 'text', 3: 'image', 34: 'voice', 43: 'video', 47: 'emoticon',
                       62: 'short_video'}.get(kind, '')
        share_card = kind == 49 and card.get('kind') in ('link', 'app_share')
        if media_kind:
            text = _media_label(kind)
        elif share_card:
            title = _display(card.get('title'))
            url = card.get('url')
            try:
                parsed = urlsplit(url) if isinstance(url, str) and len(url) <= 2048 else None
                if not parsed or parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
                    url = None
            except ValueError:
                url = None
            text = '\n'.join(value for value in (title, url) if value) or '[微信分享]'
            format_name = card['kind']
        elif kind == 49 and isinstance(row.get('quote'), dict):
            public = row['quote']
            target = public.get('target')
            target = target if isinstance(target, dict) else {}
            text = public.get('reply_text') if isinstance(public.get('reply_text'), str) else ''
            referenced_id = quote_server_id(target.get('server_id')) if target.get('conversation') == peer else ''
            preview = _display(target.get('text')) or _display(target.get('preview')) or _media_label(target.get('message_type'))
            reference, format_name = (text, referenced_id, preview), 'quote'
        elif kind == 49 and ('quote' not in row) and (legacy := native_quote_fields(metadata, peer=peer)) is not None:
            title, referenced_id, preview = legacy
            text = title or _display(card.get('text'))
            if isinstance(card.get('quoted_text'), str):
                preview = card['quoted_text']
            elif preview.lstrip().startswith('<'):
                preview = ''
            quoted_type = card.get('quoted_type')
            if type(quoted_type) is int and quoted_type in QUOTE_MEDIA:
                preview = _media_label(quoted_type)
            reference, format_name = (text, referenced_id, _display(preview) or '[原消息不可用]'), 'quote'
        elif kind == 49 and card.get('kind') == 'quote':
            text = _display(card.get('text'))
            preview = _display(card.get('quoted_text')) or _media_label(card.get('quoted_type'))
            reference, format_name = (text, '', preview), 'quote'
        elif kind == 49 and isinstance(file := row.get('file'), dict) and (name := _display(file.get('name'), 180)):
            text, format_name, media_kind = f'[文件] {name}', 'file', 49
        elif kind != 1:
            text, format_name, is_file, notice = _card_summary(kind, card, metadata)
            if is_file:
                media_kind = 49
        if not isinstance(text, str) or (not text.strip() and reference is None):
            return None
        name = name_of(peer) or peer
        me = p['sender_id']
        outgoing = p['route']['sender'] == me
        sender_id, sender_name = (me, '机器人') if outgoing else (peer, name)
        if room and not outgoing:
            # Only the public author projection identifies the author, not the envelope.
            author = row.get('author')
            member = (author.get('id') if isinstance(author, dict)
                      and author.get('source') == 'wechat_message_database' else None)
            if isinstance(member, str) and WECHAT_ID.fullmatch(member) and '@' not in member and member != me:
                sender_id, sender_name = member, name_of(member) or member
            else:
                sender_id, sender_name = '', '未标识群成员'
        event = dict(content=text, sessionId=peer, sessionType='group' if room else 'private',
                     sourceName=name, groupName=name if room else '',
                     senderName=sender_name, senderWxid=sender_id,
                     talkerId='' if room else peer, rawid=p['id'], type=kind,
                     timestamp=int(time.time()), _roomEnvelope=room, _wercAccount=self.account,
                     _wercOutgoing=outgoing, _wercFormat=format_name, _wercNotice=notice)
        try:
            event['timestamp'] = int(datetime.fromisoformat(p.get('observed_at', '')).timestamp())
        except (TypeError, ValueError, OverflowError, OSError):
            pass
        if room and not outgoing and (kind == 1 or reference is not None):
            event['_wercAtBot'] = _mentions_login_account(row.get('mentions'), me)
        if share_card:
            event['_wercShareTitle'] = title
        server_id, position = native_server_id(msg.get('native_message_id')), row.get('position')
        if server_id:
            event['_wercNativeKey'] = (self.account, peer, server_id)
        if type(position) is int and position > 0:
            event['_wercPosition'] = position
            if media_kind:
                event['_wercMedia'] = (media_kind, position)
            if kind == 3:
                event['_alphaMediaUrl'] = f'werc-image:{position}'
            quote_card = kind == 49 and row.get('app_subtype') == 57
            if server_id and not outgoing and (kind == 1 or (room and share_card) or quote_card):
                event['_wercQuote'] = {'account_id': self.account, 'username': peer,
                                       'position': position, 'server_id': server_id}
        if reference is not None:
            _, referenced_id, preview = reference
            event['_wercReference'] = {
                'key': (self.account, peer, referenced_id) if referenced_id else None,
                'preview': preview,
            }
        return event

    def _native_location(self, row):
        peer = self.native_peer(row, include_outgoing=True)
        if peer:
            msg = row['payload'].get('message')
            position = row.get('position')
            if isinstance(msg, dict) and type(position) is int and position > 0:
                server_id = native_server_id(msg.get('native_message_id'))
                if server_id:
                    return (self.account, peer, server_id), position
        return None

    def _exact_row(self, key, position):
        rows = self.page(position - 1, 1, timeout=(1, 3))['data']
        return rows[0] if rows and self._native_location(rows[0]) == (key, position) else None

    def _lookup_reference(self, key, before=None):
        account, peer, server_id = key
        try:
            document = self.request('GET', 'messages/native/lookup',
                                    params={'account_id': account, 'conversation': peer, 'server_id': server_id},
                                    timeout=(1, 3)).json()
        except WeRCError as e:
            if e.status == 404 and e.upstream_code == 'NOT_FOUND':
                if before is None:
                    before = self.page(-1, 1, timeout=(1, 2))['next_cursor'] + 1
                return self._scan_reference(key, before)  # Legacy router has no lookup endpoint.
            if e.status == 404 and e.upstream_code == 'MESSAGE_NOT_IN_OBSERVATIONS':
                return None
            raise
        return document.get('data') if isinstance(document, dict) else None

    def _scan_reference(self, key, before):
        # Legacy compatibility: an incomplete or ambiguous scan is a miss.
        after, match = 0, None
        deadline = time.monotonic() + 4
        while after < before - 1 and time.monotonic() < deadline:
            page = self.page(after, timeout=(1, 2))
            rows, next_cursor = page['data'], page['next_cursor']
            if not rows:
                return match
            if next_cursor <= after:
                return None
            for row in rows:
                location = self._native_location(row)
                if location and after < location[1] < before and location[0] == key:
                    if match is not None and match['position'] != location[1]:
                        return None
                    match = row
            after = next_cursor
        return match if after >= before - 1 else None

    def _record_from_row(self, row):
        event = self.event(row, state.get_chat_name, for_lookup=True) if row else None
        if event is None or event['_wercNotice']:
            return None
        peer, text = event['sessionId'], event['content']
        group = event['_roomEnvelope']
        uid = werc_sender_id(event)
        if group and event['type'] == 1:
            text = native_group_body(text)
        return dict(sender=event['senderName'], content=text, user_id=uid,
                    group_id=_wxid_to_int(peer) if group else None, is_group=group,
                    segments=[{'type': 'text', 'data': {'text': text}}] if text else [],
                    native_key=event['_wercNativeKey'], ts=event['timestamp'],
                    werc_quote=event.get('_wercQuote'), native_type=event['type'],
                    native_position=event['_wercPosition'],
                    native_media=event.get('_wercMedia'),
                    quote_preview=(event.get('_wercReference') or {}).get('preview'))

    def resolve_inbound_reference(self, event):
        key = event['_wercReference']['key']
        before = event.get('_wercPosition')
        if not key or key != (self.account, event['sessionId'], key[2]) or not before:
            return None
        if key == event.get('_wercNativeKey'):
            return None  # Self-reference is not an earlier observation.
        try:
            locator = state.werc_locator(self.account, key=key)
            if locator:
                mid, _, position = locator
                if position >= before:
                    return None
                cached = state.get_message(mid)
                if cached and cached.get('native_key') == key:
                    return mid
                row = self._exact_row(key, position)
            else:
                row = self._lookup_reference(key, before)
                location = self._native_location(row)
                if not location or location[0] != key or location[1] >= before:
                    return None
            record = self._record_from_row(row)
            if record is None:
                return None
            if not locator:
                mid = state.werc_message_id(key, row['position'])
            state.remember_message(mid, contact='', **record)
            return mid
        except (ValueError, OSError, requests.RequestException, sqlite3.Error) as e:
            log.warning('WeRC 入站引用无法按原消息 ID 回查，保留预览（%s）',
                        str(e) if isinstance(e, WeRCError) else type(e).__name__)
            return None

    def restore_message(self, mid):
        locator = state.werc_locator(self.account, mid=mid)
        if locator:
            _, key, position = locator
            return self._record_from_row(self._exact_row(key, position))
        return None

    def quoted_media(self, media, max_bytes, *, live=False):
        kind, position = media
        route, segment, mime, _ = QUOTE_MEDIA[kind]
        if max_bytes <= 0 or (route == 'file' and not state.werc_file_origin()):
            return None
        path = f'messages/native/{position}/{route}'
        options = {'params': {'account_id': self.account}, 'timeout': (2, 12)}
        # Bridge-initiated downloads share one lane, including the historical get_msg path.
        try:
            with MEDIA_LOCK if route != 'voice' else nullcontext():
                if live and route == 'image':
                    self.request('POST', path, **options)
                try:
                    response = self.request('GET', path, stream=True, **options)
                except WeRCError as e:
                    missing_code = 'ASSET_NOT_FOUND' if route == 'video' else 'RECEIVED_MEDIA_NOT_FOUND'
                    if (route == 'voice' or (live and route == 'image') or e.status != 404
                            or e.upstream_code != missing_code or e.retryable is False):
                        raise
                    self.request('POST', path, **options)
                    response = self.request('GET', path, stream=True, **options)
                with response:
                    limit = min(max_bytes, MEDIA_BYTES_LIMIT)
                    data = bytearray()
                    if not response.headers.get('Content-Type', '').lower().startswith(mime):
                        return None
                    for chunk in response.iter_content(65536):
                        if len(data) + len(chunk) > limit:
                            log.warning('WeRC %s超过桥接大小限制，保留占位', route)
                            return None
                        data.extend(chunk)
                    if not data:
                        return None
                    if route == 'file':
                        disposition = response.headers.get('Content-Disposition', '')
                        name = unquote(disposition.partition("filename*=UTF-8''")[2])
                        return state.werc_file_segment(bytes(data), name)
                    return {'type': segment, 'data': {'file': 'base64://' + base64.b64encode(data).decode('ascii')}}
        except (ValueError, requests.RequestException) as e:
            self.log_media_error(route, e)
        return None

    @staticmethod
    def log_media_error(route, e):
        if isinstance(e, WeRCError):
            item = '取图' if route == 'image' else route + '媒体读取'
            why = ('暂忙，已跳过本次下载' if e.status == 429 else '不可重试，已保留占位'
                   if e.status == 422 or e.retryable is False else '失败，已保留占位')
            flag = '' if e.retryable is None else f'；retryable={str(e.retryable).lower()}'
            log.warning('WeRC %s%s：%s%s；未自动重试', item, why, e, flag)
        else:
            log.warning('WeRC %s媒体读取失败，保留占位（%s）', route, type(e).__name__)

    def download_media(self, url):
        prefix, _, pos = url.partition(':')
        if prefix != 'werc-image' or not pos.isdecimal(): raise ValueError('无效原生图片位置')
        path = f'messages/native/{int(pos)}/image'; q = {'account_id': self.account}
        with MEDIA_LOCK:
            # Exactly one download attempt. A rejected POST must not read a stale preview.
            self.request('POST', path, params=q)
            return self.request('GET', path, params=q)

    def listen(self, bridge, state):
        from werc_directory import roster

        bridge.start_werc_workers()
        # Cursor belongs to this bridge run: reconnect resumes; explicit fresh start tails only new events.
        if not hasattr(bridge, 'werc_cursor'):
            bridge.werc_cursor = self.page(-1, 1)['next_cursor']
            bridge._prefetch_contact_names()
        try:
            stream = self.request('GET', 'messages/native/stream', stream=True,
                                  params={'account_id': self.account},
                                  headers={'Last-Event-ID': str(bridge.werc_cursor), 'Accept':'text/event-stream'})
            with stream:
                if 'text/event-stream' not in stream.headers.get('Content-Type',''):
                    raise ValueError('WeRC 未返回原生消息流')
                bridge._sse_session = stream
                for kind, body in sse_events(stream.iter_lines(chunk_size=128)):
                    if not state.running or bridge.stop_requested.is_set(): return
                    if kind == 'stream.closed': raise ValueError('WeRC 已关闭消息流，请检查授权和连接')
                    if kind == 'receive.status':
                        bridge.werc_connected = True
                        gaps = body.get('gaps') or 0
                        if gaps != getattr(bridge,'werc_gaps',0): log.warning('WeRC 原生观测缺口：%s',gaps)
                        bridge.werc_gaps = gaps
                        continue
                    if kind != 'message.received': continue
                    pos = int(body['position'])
                    if pos <= bridge.werc_cursor: continue
                    peer = self.native_peer(body)
                    self._remember_sessions((peer or self.native_peer(body, include_outgoing=True),))
                    if is_werc_group(peer):
                        roster.note_groups(self.account, (peer,))
                    event = self.event(body, state.get_chat_name)
                    if event:
                        self._remember_group_author(event)
                        if not state.paused.is_set() and not bridge.accept_werc(event, self):
                            return
                    bridge.werc_cursor = pos  # Accepted into current run, not a downstream acknowledgement.
        finally:
            bridge._sse_session = None
            bridge.werc_connected = False

    def _prepare_asset(self, kind, data, attachments):
        value = data.get('file') or data.get('url') or ''
        if not isinstance(value, str):
            raise ValueError('附件地址必须是字符串')
        filename = Path(data.get('name') or ('attachment.' + {'image':'png','file':'bin','record':'wav','video':'mp4'}[kind])).name
        if value.startswith('base64://'):
            if len(value) > 12 * 1024**2: raise ValueError('内联附件过大')
            raw = base64.b64decode(value[9:], validate=True)
        else:
            if value.startswith('file:///'): value = url2pathname(value[7:])
            if '://' in value or value.startswith(('\\\\','//')): raise ValueError('不从远程路径读取附件')
            path = Path(value).resolve()
            if not attachments or not path.is_relative_to(Path(attachments).resolve()) or not path.is_file():
                raise ValueError('仅接收 base64 或已配置附件目录内的文件')
            if path.stat().st_size > 8 * 1024**2: raise ValueError('附件超过本桥接 8 MiB 限制')
            raw = path.read_bytes(); filename = path.name
        upload_kind, send_kind = MEDIA[kind]
        file_part = (filename, raw)
        if kind == 'image' and raw.startswith((b'GIF87a', b'GIF89a')):
            # WeRC checks the filename as well as the bytes. Do not transcode the GIF.
            upload_kind, send_kind = 'emoticons', 'emoticon'
            file_part = (Path(filename).stem + '.gif', raw, 'image/gif')
        return upload_kind, send_kind, file_part

    def _upload_asset(self, asset):
        upload_kind, send_kind, file_part = asset
        asset_id = self.request('POST', 'media/' + upload_kind,
                                params={'account_id': self.account}, files={'file': file_part}).json()['data']['id']
        return send_kind, asset_id

    def _resolve_quote(self, store, mid, peer):
        if mid is None:
            return None, 'reply_target_miss'
        original = store.get_message(mid)
        cached = original or {}
        key, quote = cached.get('native_key'), cached.get('werc_quote')
        scope = (self.account, peer)
        private = not is_werc_group(peer)
        if (key and key[:2] != scope) or (quote and (quote.get('account_id'), quote.get('username')) != scope):
            return None, 'source_scope_mismatch'
        kind = cached.get('native_type')
        if kind not in (None, 1, 49):
            return None, 'source_type_unsupported'
        position = cached.get('native_position')
        if quote and native_server_id(quote.get('server_id')):
            # Merged private text already carries the last verified text observation.
            bound = key == (*scope, quote['server_id']) or (private and not key and kind is None)
            quote_position = quote.get('position')
            if bound and type(quote_position) is int and quote_position > 0 and position in (None, quote_position):
                return quote, None

        locator = store.werc_locator(None, mid=mid)
        if locator:
            _, saved_key, saved_position = locator
            if saved_key[:2] != scope:
                return None, 'source_scope_mismatch'
            if key and key != saved_key:
                return None, 'source_identity_unconfirmed'
            if position not in (None, saved_position):
                return None, 'source_identity_unconfirmed'
            key, position = saved_key, saved_position
        elif not key and quote:
            key = (*scope, quote.get('server_id'))
            if position is None:
                position = quote.get('position')
        if not key or not native_server_id(key[2]):
            return None, 'native_identifier_missing' if original else 'reply_target_miss'

        row = self._exact_row(key, position) if type(position) is int and position > 0 else None
        if row is None:
            row = self._lookup_reference(key)
        if row is None:
            return None, 'source_identity_unconfirmed'
        location = self._native_location(row)
        if not location or location[0] != key:
            if self.native_peer(row, include_outgoing=True) != peer:
                return None, 'source_scope_mismatch'
            return None, 'source_identity_unconfirmed' if location else 'native_identifier_missing'
        if position is not None and location[1] != position:
            return None, 'source_identity_unconfirmed'
        source = self.event(row, lambda _: '', for_lookup=True)
        quote = (source or {}).get('_wercQuote')
        if quote:
            return quote, None
        if source and (source['type'] != 1 or source['_wercOutgoing']):
            return None, 'source_type_unsupported'
        return None, 'source_identity_unconfirmed'

    def send_onebot(self, action, params, state, config):
        receipts = []
        data = {'receipts': receipts}
        outcome = '普通发送'
        phase, error_code = 'prepare', 'invalid_request'
        group, reply_mid, quote_reason = False, None, None
        outbox_code = None
        try:
            chain = onebot_segments(params['message'], params.get('auto_escape', False))
            if not isinstance(chain, list) or not all(isinstance(x, dict) and isinstance(x.get('type'), str)
                    and isinstance(x.get('data'), dict) for x in chain):
                raise ValueError('无效的 OneBot 消息链')
            replies = [seg['data'].get('id') for seg in chain if seg['type'] == 'reply']
            if replies:
                outcome = '原生引用不可用'
            group = onebot_is_group(action, params)
            if len(replies) == 1 and re.fullmatch(r'[1-9][0-9]{0,9}', str(replies[0])):
                if int(replies[0]) < 2**31:
                    reply_mid = int(replies[0])
            target = int(params['group_id' if group else 'user_id'])
            phase, error_code = 'resolve', 'session_unconfirmed'
            peer = self._resolve_session(target, group)
            if not peer:
                if replies:
                    quote_reason = 'source_scope_mismatch'
                raise ValueError('当前 WeRC 账号的原生记录没有唯一可确认的微信会话映射，不按昵称猜测')
            phase, error_code = 'prepare', 'invalid_request'
            quote = None
            quote_scope = '群' if group else '私聊'
            jobs, mentions, text = [], [], ''

            def flush_text():
                nonlocal text
                body = text.strip()
                if mentions:
                    if not body or len(mentions) > 8:
                        raise ValueError('原生 @ 需要文字正文，单条最多提醒 8 位成员')
                    jobs.append(('mention', (mentions.copy(), body)))
                    mentions.clear()
                elif body:
                    jobs.append(('text', text))
                text = ''

            for seg in chain:
                kind, d = seg['type'], seg['data']
                if kind == 'text':
                    text += d['text']
                elif kind == 'at':
                    qq = d['qq']
                    if config.MENTION_AS_TEXT:
                        text += '@' + str((state.get_member_name(int(qq)) or qq) if str(qq).isdigit() else qq) + ' '
                    else:
                        member = self._mention_member(peer, qq) if group else None
                        if not member:
                            raise ValueError('无法验证要提醒的群成员；不支持原生 @ 全体或昵称猜测')
                        if member not in mentions:
                            mentions.append(member)
                elif kind == 'reply':
                    continue
                elif kind in MEDIA:
                    flush_text()
                    jobs.append((kind, d))
                else:
                    if replies:
                        quote_reason = 'reply_body_unsupported'
                    raise ValueError(f'不支持的 OneBot 段：{kind}')
            flush_text()
            if not jobs:
                if replies:
                    quote_reason = 'reply_body_unsupported'
                raise ValueError('没有可发送内容')
            if replies:
                if jobs[0][0] != 'text' or any(kind == 'mention' for kind, _ in jobs):
                    quote_reason = 'reply_body_unsupported'
                elif len(replies) != 1:
                    quote_reason = 'multiple_reply_targets'
                else:
                    try:
                        quote, quote_reason = self._resolve_quote(state, reply_mid, peer)
                    except (ValueError, OSError, sqlite3.Error, requests.RequestException) as e:
                        quote_reason = 'source_identity_ambiguous' if isinstance(e, WeRCError) and e.status == 409 else 'quote_lookup_failed'
                        log.warning('WeRC %s引用 [%s] reply_id=%s：%s', quote_scope, quote_reason, reply_mid,
                                    str(e) if isinstance(e, WeRCError) else type(e).__name__)
                if quote is None:
                    data.update(quote='omitted', quote_reason=quote_reason)
                    outcome = '普通发送'
                    log.info('WeRC %s引用 [omitted/%s] reply_id=%s：发送前已移除引用段', quote_scope, quote_reason, reply_mid)
            phase = 'upload'
            jobs = [
                (kind, self._prepare_asset(kind, value, config.ASTRBOT_ATTACHMENTS)) if kind in MEDIA else (kind, value)
                for kind, value in jobs
            ]
            if quote:
                # Send it first so a rejected/unknown quote cannot send media or plain text.
                jobs[0] = ('quote', jobs[0][1])
            else:
                # Keep ordinary sends' existing upload-before-send behavior.
                jobs = [self._upload_asset(value) if kind in MEDIA else (kind, value)
                        for kind, value in jobs]
            for kind, value in jobs:
                key = uuid.uuid4().hex
                if kind == 'quote':
                    outcome = '原生引用发送未确认'
                    message = {k: v for k, v in quote.items() if k != 'account_id'}
                    phase = 'send'
                    try:
                        ticket = self.request('POST', 'messages/send/quote', json={
                            'account_id': self.account,
                            'message': {**message, 'text': value, 'idempotency_key': key},
                        }).json()['data']
                    except WeRCError as e:
                        # This exact validation error is returned before WeRC creates an outbox task.
                        if group or (e.status, e.upstream_code) != (422, 'QUOTE_SOURCE_TYPE_UNSUPPORTED'):
                            raise
                        quote_reason = 'source_type_unsupported'
                        data.update(quote='omitted', quote_reason=quote_reason)
                        log.info('WeRC 私聊引用 [omitted/%s] reply_id=%s：%s', quote_reason, reply_mid, e)
                        kind = 'text'
                if kind == 'mention':
                    members, text = value
                    phase = 'send'
                    ticket = self.request('POST', 'messages/send/mention', json={
                        'account_id': self.account,
                        'message': {'username': peer, 'members': members, 'text': text, 'idempotency_key': key},
                    }).json()['data']
                elif kind != 'quote':
                    outcome = '普通发送'
                    if kind in MEDIA and quote:
                        phase = 'upload'
                        kind, value = self._upload_asset(value)
                    payload = {'text': value, 'wait_seconds': 2} if kind == 'text' else {'asset_id': value}
                    phase = 'send'
                    ticket = self.request('POST', 'messages/send-' + kind, headers={'Idempotency-Key':key}, json={'account_id':self.account, 'username':peer, **payload}).json()['data']
                status = ticket['state']
                metadata = ticket.get('metadata')
                task = metadata.get('id') if isinstance(metadata, dict) else None
                receipts.append({'kind':kind,'state':status,'task':task})
                if kind == 'quote':
                    log.info('WeRC 原生引用发件箱：%s reply_id=%s', status, reply_mid)
                else:
                    log.info('WeRC %s发件箱：%s', '原生引用' if kind == 'quote' else '普通发送', status)
                if status not in ('queued','submitting','awaiting_approval','server_accepted','recipient_confirmed'):
                    phase = 'outbox'
                    not_sent = status in ('rejected', 'canceled', 'expired')
                    error_code = 'outbox_not_sent' if not_sent else 'outbox_unknown'
                    if kind == 'quote':
                        quote_reason = 'quote_outbox_rejected' if not_sent else 'quote_send_unconfirmed'
                        if not_sent:
                            outcome = '原生引用未发送'
                    code = ticket.get('error_code')
                    if isinstance(code, str) and WERC_ERROR_CODE.fullmatch(code):
                        outbox_code = code
                    reason = f'（WeRC 错误码 {outbox_code}）' if outbox_code else ''
                    raise ValueError(f'发件箱状态 {status}{reason}，请在 WeRC 核对；未自动重发')
            done = all(r['state'] in ('server_accepted','recipient_confirmed') for r in receipts)
            return {'status':'ok' if done else 'async','retcode':0 if done else 1,'data':data}
        except (ValueError, KeyError, TypeError, OSError, requests.RequestException) as e:
            error = {'phase': phase, 'code': error_code}
            if outbox_code:
                error['werc_code'] = outbox_code
            if isinstance(e, WeRCError):
                error.update(code=e.code, http_status=e.status)
                if e.upstream_code:
                    error['werc_code'] = e.upstream_code
            detail = str(e)
            if phase == 'send' and (not isinstance(e, WeRCError) or e.status >= 500 or e.status == 408):
                error['code'] = 'send_unconfirmed'
                if outcome == '原生引用发送未确认':
                    quote_reason = 'quote_send_unconfirmed'
                detail += '；发送结果未确认，请在 WeRC 核对；未自动重发'
            if phase == 'send' and isinstance(e, WeRCError) and e.status < 500 and e.status != 408:
                if outcome == '原生引用发送未确认':
                    quote_reason = 'quote_upstream_rejected'
                    outcome = '原生引用不可用（WeRC 拒绝请求）'
                else:
                    outcome = '普通发送被拒绝'
            elif outcome == '普通发送' and error['code'] in ('outbox_unknown', 'send_unconfirmed'):
                outcome = '普通发送未确认'
            wording = f'{outcome}：{detail}'
            if outcome.startswith('原生引用'):
                wording += '；未补发普通文本'
            if quote_reason:
                error['quote_reason'] = quote_reason
                log.warning('WeRC [%s/%s/%s] reply_id=%s：%s', phase, error['code'], quote_reason, reply_mid, wording)
            else:
                log.warning('WeRC [%s/%s] %s', phase, error['code'], wording)
            data['error'] = error
            return {'status':'failed','retcode':100,'wording':wording,'data':data}
