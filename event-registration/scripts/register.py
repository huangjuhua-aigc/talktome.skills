#!/usr/bin/env python3
"""Activity ID + phone -> first draft. Confirm and edit in the miniapp; no SMS login."""
import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

BASE = os.environ.get('TALKTOME_EVENT_API_BASE', 'https://meetpeer-api.huangjuhua.cn').rstrip('/')
LOCAL_STATE = Path(os.environ.get('LOCALAPPDATA') or os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local' / 'state'))
ROOT = Path(os.environ.get('TALKTOME_EVENT_STATE_DIR', str(LOCAL_STATE / 'TalkToMe' / 'event-registration')))

class ApiError(Exception):
    def __init__(self, code, message, status=0):
        super().__init__(message)
        self.code, self.status = code, status

def write_private(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    with temp.open('w', encoding='utf-8') as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
    os.chmod(temp, 0o600)
    temp.replace(path)

def read_json(path, fallback=None):
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else fallback

def normalize_phone(phone):
    national = re.sub(r'[\s-]', '', phone.strip())
    national = re.sub(r'^(?:\+86|86)(?=1\d{10}$)', '', national)
    if not re.fullmatch(r'1\d{10}', national):
        raise ApiError('INVALID_PHONE', '请提供本人中国大陆 11 位手机号')
    return '+86' + national

class Client:
    def __init__(self, base=BASE, root=ROOT):
        parsed = urllib.parse.urlparse(base)
        if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost')):
            raise ValueError('Only HTTPS or local test HTTP is supported')
        self.base = base
        self.root = root / hashlib.sha256(base.encode()).hexdigest()[:16]

    def call(self, path, payload):
        headers = {'Content-Type': 'application/json', 'x-client-source': 'skill'}
        req = urllib.request.Request(self.base + path, data=json.dumps(payload).encode(), headers=headers, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                err = json.loads(exc.read()).get('error', {})
            except (ValueError, AttributeError):
                err = {}
            raise ApiError(err.get('code', 'HTTP_ERROR'), err.get('message', '服务暂不可用，请稍后重试'), exc.code) from None

    def context_path(self, activity):
        if not re.fullmatch(r'[a-f0-9]{16}', activity):
            raise ApiError('INVALID_ACTIVITY_ID', '请复制报名页的活动编号')
        return self.root / ('form-' + activity + '.json')

    def form(self, activity, persist=True):
        path = self.context_path(activity)
        form = self.call('/api/public/events/get', {'activityId': activity})
        if persist:
            write_private(path, form)
        return form

    def status(self, activity, phone):
        phone = normalize_phone(phone)
        form = self.form(activity)
        return self.call('/api/public/events/phone-draft/check', {'eventId': form['event']['id'], 'phone': phone})

    def save(self, activity, answers, phone):
        phone = normalize_phone(phone)
        context = self.context_path(activity)
        previous = read_json(context)
        if previous is None:
            self.form(activity)
            raise ApiError('FORM_REVIEW_REQUIRED', '已获取真实表单，请按当前题目核对答案后重新保存。')
        current = self.form(activity, persist=False)
        kept, changed = reconcile(previous['questions'], current['questions'], answers)
        if changed:
            write_private(context, current)
            return {'saved': False, 'code': 'FORM_UPDATED', 'changedQuestionIds': changed, 'compatibleAnswers': kept, 'questions': current['questions']}
        if current['event']['status'] != 'open':
            raise ApiError('REGISTRATION_CLOSED', '活动已停止报名')
        body = {'eventId': current['event']['id'], 'phone': phone, 'formVersion': current['formVersion'], 'answers': kept}
        fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        phone_key = hashlib.sha256(phone.encode()).hexdigest()[:16]
        pending_path = self.root / ('pending-' + activity + '-' + phone_key + '.json')
        pending = read_json(pending_path, {})
        if pending.get('fingerprint') != fingerprint:
            pending = {'fingerprint': fingerprint, 'key': str(uuid.uuid4())}
            write_private(pending_path, pending)
        try:
            result = self.call('/api/public/events/phone-draft', {**body, 'operationKey': pending['key']})
        except ApiError as exc:
            if exc.code == 'FORM_UPDATED':
                # Keep the previous context: next invocation compares it with the fresh questions.
                return {'saved': False, 'code': exc.code, 'message': '填写期间表单更新，请重新读取题目并核对后保存。'}
            raise
        if result.get('result', {}).get('saved') is not True:
            raise ApiError('SAVE_NOT_CONFIRMED', '服务端未确认保存成功，请稍后重试或前往小程序。')
        # Retain the key for exact retries after success; no answers or login credentials are cached.
        write_private(context, current)
        return {'saved': True, 'activityId': activity, 'title': current['event']['title'], 'expiresAt': result['result']['expiresAt'], 'message': '草稿已保存，请在小程序用同一手机号登录，回到同一活动同步资料、核对提交；尚未完成报名。后续修改请在小程序完成。'}

def reconcile(previous, current, answers):
    if not isinstance(answers, dict):
        raise ApiError('INVALID_ANSWERS', '答案文件必须是题目 ID 到答案的 JSON 对象')
    old = {q['id']: q for q in previous}
    now = {q['id']: q for q in current}
    kept, changed = {}, []
    for key, answer in answers.items():
        if now.get(key, {}).get('type') == 'attachment':
            if answer not in (None, '', []):
                raise ApiError('ATTACHMENTS_USE_MINIAPP', '附件请回到小程序上传，可先保存其他答案。')
            continue
        if key not in now or key not in old or any(old[key].get(p) != now[key].get(p) for p in ('label', 'type', 'options')):
            changed.append(key)
        else:
            kept[key] = answer
    for key, question in now.items():
        if question.get('required') and question.get('type') != 'attachment' and kept.get(key) in (None, '', []):
            changed.append(key)
    return kept, sorted(set(changed))

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('form', 'save', 'status'):
        p = sub.add_parser(name)
        p.add_argument('activity_id')
        if name == 'save': p.add_argument('--answers', type=Path, required=True)
        if name in ('save', 'status'): p.add_argument('--phone', required=True, help='本人手机号；不发送短信')
    args = parser.parse_args()
    client = Client()
    if args.command == 'form': result = client.form(args.activity_id)
    elif args.command == 'save': result = client.save(args.activity_id, read_json(args.answers), args.phone)
    else: result = client.status(args.activity_id, args.phone)
    print(json.dumps(result, ensure_ascii=False, indent=2))

if __name__ == '__main__':
    try: main()
    except ApiError as exc:
        print(json.dumps({'error': {'code': exc.code, 'message': str(exc)}}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError) as exc:
        print(json.dumps({'error': {'code': 'LOCAL_OR_NETWORK_ERROR', 'message': str(exc)}}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
