"""Account-scoped WeRC conversation metadata. Never used to authorize or route sends."""

import json
import logging
import os
from pathlib import Path
import threading

import requests

import config
from werc_adapter import WeRC, WeRCError, is_werc_group

log = logging.getLogger('ob11-bridge')
REFRESH_SECONDS = 120
OPTIONAL_SCOPE_ERRORS = (401, 403, 404)


def current_account():
    return config.config.get('werc_account_id', '') if config.MESSAGE_SOURCE == 'werc' else ''


def display_value(value, username):
    if not isinstance(value, str):
        return ''
    value = value.strip()
    lower = value.casefold()
    if (lower == username.casefold() or value.isdecimal() or lower.startswith(('wxid_', 'gh_'))
            or lower.endswith(('@chatroom', '@im.chatroom', '@openim'))):
        return ''
    return value


def named_row(kind, username, nickname='', remark=''):
    return {'kind': kind, 'nickname': display_value(nickname, username), 'remark': display_value(remark, username)}


def display_name(row):
    return row['remark'] or row['nickname']


def directory_kind(category, username):
    if category == 'group' and is_werc_group(username):
        return 'group'
    if category == 'friend' and not username.lower().startswith('gh_') and not username.endswith(('@chatroom', '@im.chatroom', '@openim')):
        return 'friend'
    if category in ('subscription', 'official_service') or (category == 'service' and username.startswith('gh_')):
        if not username.endswith(('@chatroom', '@im.chatroom')):
            return 'official'
    return None


def _read_json(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


class ConversationDirectory:
    def __init__(self, data_dir):
        self.path = Path(data_dir) / 'werc_conversation_directory.json'
        self._accounts = _read_json(self.path)
        # The old manual import file is already keyed by WeRC account. Do not
        # import the legacy, unscoped chat_names.json or observed-contact cache.
        for account, names in _read_json(self.path.with_name('werc_group_names.json')).items():
            if account not in self._accounts and isinstance(names, dict):
                groups = {u: name for u, v in names.items() if is_werc_group(u)
                          and (name := display_value(v, u))}
                self._accounts[account] = {'groups': groups, 'directory': {}}
        self._writes = threading.Lock()
        self._observed_lock = threading.Lock()
        self._observed_groups = {}

    def _account(self, account):
        return self._accounts.get(account, {}) if account else {}

    def snapshot(self, account):
        if not account:
            return {}
        cached = self._account(account)
        with self._observed_lock:
            groups = {u: named_row('group', u) for u in self._observed_groups.get(account, ())}
        groups.update((u, named_row('group', u, name)) for u, name in cached.get('groups', {}).items())
        for username, row in cached.get('directory', {}).items():
            if row['kind'] != 'group' or display_name(row) or username not in groups:
                groups[username] = row
        return groups

    def note_groups(self, account, rooms):
        if not account:
            return 0
        with self._observed_lock:
            observed = self._observed_groups.setdefault(account, set())
            new = set(rooms) - observed
            observed.update(new)
            return len(new)

    def _save(self, account, cache):
        if cache == self._account(account):
            return
        # Publish a new snapshot without making queries wait for network or disk.
        self._accounts = {**self._accounts, account: cache}
        tmp = self.path.with_suffix('.tmp')
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self._accounts, ensure_ascii=False), encoding='utf-8')
            os.replace(tmp, self.path)
        except OSError:
            log.warning('WeRC 会话名册已更新，但无法保存到本机缓存。')

    def _apply(self, account, rows, *, friends_only=False):
        if not rows:
            return 0
        cached = self._account(account)
        previous = cached.get('directory', {})
        directory = {}
        validated = False
        for item in rows:
            if not isinstance(item, dict):
                continue
            username, category = item.get('username'), 'friend' if friends_only else item.get('category')
            if (not isinstance(username, str) or not username or username != username.strip()
                    or not isinstance(category, str) or not category):
                continue
            validated = True
            kind = directory_kind(category, username)
            old = previous.get(username)
            if not kind or (friends_only and old and old['kind'] != 'friend'):
                continue
            row = named_row(kind, username, item.get('nickname'), item.get('remark'))
            directory[username] = old if old and old['kind'] == kind and not display_name(row) else row
        if friends_only:
            if not directory:
                return 0
            # The fallback snapshot only replaces friends.
            directory.update((username, row) for username, row in previous.items() if row['kind'] != 'friend')
        if validated:
            self._save(account, {**cached, 'directory': directory})
        return sum(row['kind'] == 'group' and bool(display_name(row)) for row in directory.values()) if validated else 0

    def refresh(self, source, *, manual=False):
        """Use the classified directory first; legacy scopes can only fill their own kind."""
        with self._writes:
            try:
                rows = source.fetch_directory()
            except WeRCError as e:
                if e.status not in OPTIONAL_SCOPE_ERRORS:
                    raise
                if manual:
                    return self._merge_group_names(source.account, source.fetch_group_names())
                # The old endpoint proves friendship, but cannot establish any
                # other category. No fallback to the unclassified contacts API.
                self._apply(source.account, source.fetch_friends(), friends_only=True)
                return 0
            return self._apply(source.account, rows)

    def _merge_group_names(self, account, document):
        if not account or not isinstance(document, dict) or document.get('account_id') != account:
            raise ValueError('群名数据与当前 WeRC 授权账号不一致。')
        groups = document.get('data')
        if not isinstance(groups, dict) or any(not isinstance(u, str) or not is_werc_group(u) for u in groups):
            raise ValueError('WeRC 返回了无效的群名数据。')
        names = {u: name for u, value in groups.items() if (name := display_value(value, u))}
        if names:
            cached = self._account(account)
            directory = dict(cached.get('directory', {}))
            for u, name in names.items():
                if u in directory and directory[u]['kind'] == 'group':
                    directory[u] = named_row('group', u, name)
            self._save(account, {'groups': {**cached.get('groups', {}), **names}, 'directory': directory})
        return len(names)

    def import_group_names(self, account, document):
        with self._writes:
            return self._merge_group_names(account, document)


roster = ConversationDirectory(Path(config.BRIDGE_DIR) / 'data')


def refresh_loop(stop):
    while not stop.is_set():
        try:
            roster.refresh(WeRC.from_config(config.config))
        except (ValueError, requests.RequestException) as e:
            log.debug('WeRC 会话名册刷新失败，保留同账号缓存：%s', e)
        if stop.wait(REFRESH_SECONDS):
            return
